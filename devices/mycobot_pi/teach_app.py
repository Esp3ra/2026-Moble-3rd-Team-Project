"""Windows teaching UI. Startup never connects or moves; --demo is offline."""
import argparse
import copy
import json
import math
from pathlib import Path, PurePosixPath
import queue
import re
import shlex
import subprocess
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import uuid

try:
    from .teach_model import (PARTS, load_project_snapshot, project_revision, save_project, save_pose,
                              resolve_sequence, build_assembly, validate_step)
except ImportError:
    from teach_model import (PARTS, load_project_snapshot, project_revision, save_project, save_pose,
                            resolve_sequence, build_assembly, validate_step)


LABELS = {
    'BODY': '몸통 · 거치대 → 팔레트', 'HEAD1': '머리 1 장착', 'HEAD2': '머리 2 장착',
    'ARM1_L': '팔 1 · 왼쪽 장착', 'ARM1_R': '팔 1 · 오른쪽 장착',
    'ARM2_L': '팔 2 · 왼쪽 장착', 'ARM2_R': '팔 2 · 오른쪽 장착',
    'ARM3_L': '팔 3 · 왼쪽 장착', 'ARM3_R': '팔 3 · 오른쪽 장착',
    'COMMON': '공통 대기·복귀',
}
MODE_NAMES = {'holding': '관절 고정', 'released': '관절 풀림 · 계속 받치세요',
              'blocked': '중단됨 · 상태 확인 필요', 'running': '동작 중',
              'fault_released': '고정 확인 필요 · 계속 받치세요'}


def ssh_command(host, remote):
    if not re.fullmatch(r'[A-Za-z0-9_.@-]+', host) or host.startswith('-'):
        raise ValueError('SSH 연결 이름이 올바르지 않습니다.')
    if not remote.startswith('/') or '\n' in remote or '\r' in remote:
        raise ValueError('로봇 실행 파일은 절대 경로여야 합니다.')
    journal = str(PurePosixPath(remote).parent/'events.jsonl')
    command = 'python3 -u -B {} --journal {}'.format(shlex.quote(remote), shlex.quote(journal))
    return ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5',
            '-o', 'ServerAliveInterval=5', '-o', 'ServerAliveCountMax=2', host, command]


class RemoteClient:
    """One SSH stream; only its worker owns UART. UI never waits on a pipe."""
    def __init__(self, events, host, remote):
        self.events, self.token = events, uuid.uuid4().hex
        self.commands = queue.PriorityQueue()
        self.order = 0
        self.closed = False
        self.generation = 0
        self.send_lock = threading.Lock()
        options = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       text=True, encoding='utf-8', errors='replace', bufsize=1)
        if hasattr(subprocess, 'CREATE_NO_WINDOW'):
            options['creationflags'] = subprocess.CREATE_NO_WINDOW
        self.process = subprocess.Popen(ssh_command(host, remote), **options)
        for action in (self._read, self._errors, self._write):
            threading.Thread(target=action, daemon=True).start()

    def emit(self, event):
        self.events.put((self.token, event))

    def _read(self):
        try:
            for line in self.process.stdout:
                try:
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        raise ValueError()
                    self.emit(event)
                except ValueError:
                    self.emit({'event': 'log', 'data': {'message': line.strip()}})
        finally:
            self.emit({'event': 'disconnected', 'data': {'message': '연결이 종료됐습니다. 실제 팔 상태를 확인하세요.'}})

    def _errors(self):
        for line in self.process.stderr:
            if line.strip():
                self.emit({'event': 'log', 'data': {'message': line.strip()}})

    def _write(self):
        while True:
            _, _, generation, message = self.commands.get()
            if message is None:
                return
            with self.send_lock:
                if self.closed:
                    return
                cancelled = generation != self.generation and message['op'] not in ('stop', 'disconnect')
                # This is the write's commitment boundary. A committed message
                # is already in flight and this sole writer puts it BEFORE the
                # subsequently queued STOP. The lock never spans pipe I/O.
            if cancelled:
                self.cancel_unsent(message)
                continue
            try:
                self.process.stdin.write(json.dumps(message, ensure_ascii=False)+'\n')
                self.process.stdin.flush()
            except (OSError, ValueError) as exc:
                self.emit({'event': 'disconnected', 'data': {'message': '명령 전달 실패: '+str(exc)}})
                return

    def send(self, message):
        cancelled = []
        urgent = message['op'] in ('stop', 'disconnect')
        with self.send_lock:
            if self.closed:
                return
            if urgent:
                self.generation += 1
                retained = []
                while True:
                    try:
                        item = self.commands.get_nowait()
                    except queue.Empty:
                        break
                    old = item[3]
                    if old is not None and old['op'] not in ('stop', 'disconnect'):
                        cancelled.append(old)
                    else:
                        retained.append(item)
                for item in retained:
                    self.commands.put(item)
            self.order += 1
            self.commands.put((0 if urgent else 1, self.order, self.generation, message))
        for old in cancelled:
            self.cancel_unsent(old)

    def cancel_unsent(self, message):
        if message['op'] != 'ping':
            self.emit({'event': 'error', 'id': message['id'], 'ok': False,
                       'data': {'message': '정지 요청으로 아직 전송하지 않은 명령을 취소했습니다.',
                                'cancelled_before_send': True, 'mode': 'blocked'}})

    def close(self):
        # An active worker observes EOF/SSH loss as cancellation. Never issue a
        # torque or gripper command while closing the desktop window.
        with self.send_lock:
            if self.closed:
                return
            self.closed = True
            self.generation += 1
            self.order += 1
            self.commands.put((0, self.order, self.generation, None))
        def shutdown():
            # Closing stdin can wait for a writer holding its I/O lock. Stop
            # SSH first, and keep all process/pipe cleanup off the Tk thread.
            try:
                if self.process.poll() is None:
                    self.process.terminate()
                    try:
                        self.process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                self.process.stdin.close()
            except (OSError, ValueError):
                pass
        threading.Thread(target=shutdown, daemon=True).start()


class DemoClient:
    """No network/device imports. Simulated positions stay in a demo file."""
    def __init__(self, events, schedule):
        self.events, self.schedule, self.token = events, schedule, uuid.uuid4().hex
        self.generation = 0
        self.joint_states = [1]*6
        self.state = dict(angles=[0.]*6, coords=[45.6, -63.4, 420.9, -90., 0., -90.],
                          gripper=90, fault=0, moving=0, gripper_moving=0,
                          temperatures=[25]*6, mode='holding', simulated=True)
        self.emit('ready', data=self.state)

    def emit(self, event, request=None, data=None, ok=True):
        self.events.put((self.token, dict(event=event, id=request, ok=ok, data=copy.deepcopy(data or {}))))

    def send(self, message):
        op, ident = message['op'], message['id']
        if op == 'ping':
            self.emit('pong', ident)
        elif op in ('snapshot', 'capture'):
            self.emit('result', ident, self.state)
        elif op == 'position_diagnostics':
            self.emit('result', ident, dict(snapshot=self.state, simulated=True,
                servo_position_register23=[None]*6, consistent=False))
        elif op in ('release', 'hold', 'release_joint', 'hold_joint', 'recover'):
            if op in ('release', 'hold'):
                self.joint_states = [int(op == 'hold')]*6
            elif op in ('release_joint', 'hold_joint'):
                self.joint_states[message['joint']-1] = int(op == 'hold_joint')
            self.state['mode'] = 'holding' if all(self.joint_states) else 'released'
            result = dict(self.state, joint_states=list(self.joint_states),
                          needs_hold=not all(self.joint_states), gripper_unchanged=True)
            if 'joint' in message:
                result['joint'] = message['joint']
            self.emit('result', ident, result)
        elif op == 'home':
            self.state.update(angles=[0.]*6, coords=[45.6, -63.4, 420.9, -90., 0., -90.], mode='holding')
            self.emit('result', ident, self.state)
        elif op == 'stop':
            self.generation += 1
            self.state.update(mode='blocked', moving=0, gripper_moving=0)
            self.emit('result', ident, self.state)
            self.emit('state', data=self.state)
        elif op == 'disconnect':
            self.close()
        else:
            steps = message['steps'] if op == 'run' else [dict(message, kind='grip' if op == 'grip' else 'move')]
            self.generation += 1
            generation = self.generation
            self.state['mode'] = 'running'
            self.emit('state', data=self.state)
            def tick(index=0):
                if generation != self.generation:
                    self.emit('error', ident, {'message': '연습 실행을 중단했습니다.', 'mode': 'blocked'}, False)
                    return
                if index >= len(steps):
                    self.state['mode'] = 'holding'
                    self.emit('result', ident, dict(self.state, completed=len(steps)))
                    return
                step = steps[index]
                self.emit('progress', ident, {'index': index+1, 'total': len(steps), 'label': step.get('label', step['kind'])})
                if step['kind'] == 'move':
                    self.state.update(angles=step['angles'], coords=step['coords'])
                elif step['kind'] == 'grip':
                    self.state['gripper'] = step['value']
                self.schedule(450, lambda: tick(index+1))
            self.schedule(150, tick)

    def close(self):
        self.generation += 1
        self.emit('disconnected', data={'message': '연습 연결 종료'})


class TeachApp:
    def __init__(self, root, project_path, host='mycobot', remote='', demo=False):
        self.root, self.path, self.host, self.remote, self.demo = root, Path(project_path), host, remote, demo
        if demo and not self.path.name.endswith('.demo.json'):
            self.path = self.path.with_name(self.path.stem+'.demo.json')
        self.data, self.file_revision = load_project_snapshot(self.path)
        if not demo and self.data.get('simulation'):
            raise ValueError('연습 파일은 실제 로봇에 사용할 수 없습니다. 새 등록 파일을 선택하세요.')
        self.data['simulation'] = bool(demo)
        self.events, self.client, self.connected = queue.Queue(), None, False
        self.pending, self.snapshot_data = {}, {}
        self.mode, self.dirty, self.closing = 'disconnected', False, False
        self.sequence_ids = []
        self.sequence = tk.StringVar(value='')
        self.pose_name = tk.StringVar(value='')
        self.speed, self.grip_value = tk.StringVar(value='5'), tk.StringVar(value='50')
        self.grip_low, self.grip_high, self.wait_seconds = tk.StringVar(value='48'), tk.StringVar(value='58'), tk.StringVar(value='0.5')
        self.status = tk.StringVar(value='연습 모드 · 실제 로봇 연결 없음' if demo else '연결 전 · 시작 시 자동 이동 없음')
        self.live_pose, self.live_detail = tk.StringVar(value='J1~J6  —'), tk.StringVar(value='XYZ / 자세  —')
        self.pose_detail = tk.StringVar(value='저장한 자세를 선택하세요.')
        self.project_label, self.progress_text = tk.StringVar(), tk.StringVar(value='등록 → 한 단계 시험 → 전체 시퀀스 → 조립')
        self.head = tk.StringVar(value='')
        self.left = tk.StringVar(value='')
        self.right = tk.StringVar(value='')
        self.assembly_ids, self.assembly_combos = {}, {}
        self.include_body = tk.BooleanVar(value=True)
        self.controls = {}
        self.editors = []
        self._build()
        self._refresh_lists()
        self._update_controls()
        root.after(75, self._poll)
        root.after(2000, self._heartbeat)
        root.protocol('WM_DELETE_WINDOW', self.close)
        root.bind('<Escape>', lambda _event: self.stop())

    @property
    def busy(self):
        return any(p['op'] != 'ping' for p in self.pending.values())

    def _button(self, parent, label, command, key=None, edit=False, **kwargs):
        button = ttk.Button(parent, text=label, command=command, **kwargs)
        if key:
            self.controls[key] = button
        if edit:
            self.editors.append(button)
        return button

    def _build(self):
        root = self.root
        root.title('MOBOT 조립 등록'+(' — 연습 전용' if self.demo else ''))
        root.geometry('1280x850')
        root.minsize(1100, 820)
        style = ttk.Style(root)
        style.configure('TButton', padding=(8, 6))
        style.configure('Joint.TButton', padding=(2, 3))
        style.configure('Header.TLabel', font=('맑은 고딕', 17, 'bold'))
        style.configure('Accent.TLabel', font=('맑은 고딕', 10, 'bold'))
        shell = ttk.Frame(root, padding=12)
        shell.pack(fill='both', expand=True)
        shell.columnconfigure(0, weight=1)
        shell.rowconfigure(3, weight=1)
        header = ttk.Frame(shell)
        header.grid(row=0, column=0, sticky='ew', pady=(0, 7))
        ttk.Label(header, text='MOBOT 조립 등록', style='Header.TLabel').pack(side='left')
        badge = '연습 전용 · 로봇에 전달되지 않음' if self.demo else '몸통 1 · 머리 2 · 팔 3 | 총 6종'
        ttk.Label(header, text=badge, foreground='#b45309' if self.demo else '#24615b', padding=(16, 0)).pack(side='left')
        self.stop_button = tk.Button(header, text='■ 정지  Esc', command=self.stop, bg='#b42318', fg='white',
                                     activebackground='#881b13', activeforeground='white', font=('맑은 고딕', 12, 'bold'), padx=22, pady=9)
        self.stop_button.pack(side='right')
        toolbar = ttk.Frame(shell)
        toolbar.grid(row=1, column=0, sticky='ew', pady=(0, 7))
        self._button(toolbar, '연결', self.connect, 'connect').pack(side='left')
        self._button(toolbar, '연결 해제', self.disconnect, 'disconnect').pack(side='left', padx=4)
        self._button(toolbar, '상태 새로 읽기', self.refresh, 'refresh').pack(side='left')
        self._button(toolbar, '오류 확인·정지 해제', self.recover, 'recover').pack(side='left', padx=4)
        self._button(toolbar, '다른 파일 열기', self.open_file, edit=True).pack(side='right')
        self._button(toolbar, '다른 이름으로 저장', self.save_as, edit=True).pack(side='right', padx=4)
        self._button(toolbar, '파일 저장', self.save_file, edit=True).pack(side='right')
        status = ttk.LabelFrame(shell, text='최근 로봇 읽힘 · 상태 새로 읽기로 갱신', padding=8)
        status.grid(row=2, column=0, sticky='ew', pady=(0, 9))
        status_heading = ttk.Frame(status)
        status_heading.pack(fill='x')
        ttk.Label(status_heading, textvariable=self.status, style='Accent.TLabel').pack(side='left')
        self._button(status_heading, '정밀 설정 읽기', self.diagnose_position, 'position_diagnostics').pack(side='right')
        ttk.Label(status, textvariable=self.live_pose).pack(anchor='w', pady=(3, 0))
        ttk.Label(status, textvariable=self.live_detail).pack(anchor='w')
        panes = ttk.Panedwindow(shell, orient='horizontal')
        panes.grid(row=3, column=0, sticky='nsew')
        left = ttk.LabelFrame(panes, text='1  자세 등록', padding=9)
        right = ttk.Frame(panes)
        panes.add(left, weight=3)
        panes.add(right, weight=7)
        left.columnconfigure(0, weight=1)
        left.rowconfigure(5, weight=1, minsize=100)
        teach = ttk.Frame(left)
        teach.grid(row=0, column=0, sticky='ew')
        self._button(teach, 'F  전체 풀기', self.release, 'release').pack(side='left', fill='x', expand=True)
        self._button(teach, 'H  전체 고정', self.hold, 'hold').pack(side='left', fill='x', expand=True, padx=(5, 0))
        self._button(teach, '관절별…', self.show_joint_controls, 'joint_controls').pack(side='left', padx=(5, 0))
        self.joints_window = tk.Toplevel(root)
        self.joints_window.withdraw()
        self.joints_window.title('MOBOT 관절별 풀기·고정')
        self.joints_window.transient(root)
        self.joints_window.resizable(False, False)
        self.joints_window.protocol('WM_DELETE_WINDOW', self.joints_window.withdraw)
        joints = ttk.LabelFrame(self.joints_window, text='팔·손목·잡힌 부품을 받친 뒤 조작하세요', padding=10)
        joints.pack(fill='both', expand=True, padx=10, pady=10)
        for joint in range(1, 7):
            column = joint-1
            joints.columnconfigure(column, weight=1, uniform='joints')
            ttk.Label(joints, text='J'+str(joint), anchor='center').grid(row=0, column=column, sticky='ew')
            self._button(joints, '풀기', lambda j=joint: self.release_joint(j),
                         'release_joint_'+str(joint), width=7, style='Joint.TButton').grid(row=1, column=column, sticky='ew', padx=3)
            self._button(joints, '고정', lambda j=joint: self.hold_joint(j),
                         'hold_joint_'+str(joint), width=7, style='Joint.TButton').grid(row=2, column=column, sticky='ew', padx=3, pady=(5, 0))
        ttk.Label(joints, textvariable=self.status).grid(row=3, column=0, columnspan=6, sticky='w', pady=(10, 0))
        ttk.Label(joints, text='집게 설정은 유지합니다. 풀린 축이 있으면 이동·자세 저장은 잠깁니다.').grid(row=4, column=0, columnspan=6, sticky='w')
        ttk.Label(left, text='받친 뒤 F → 목표 맞춤 → H → 목표 저장\n저장 후 손을 떼고 상태 새로 읽기로 차이를 확인합니다.', wraplength=310).grid(row=1, column=0, sticky='w', pady=8)
        name = ttk.Entry(left, textvariable=self.pose_name)
        name.grid(row=2, column=0, sticky='ew')
        self.editors.append(name)
        self._button(left, '현재 자세 저장', self.capture, 'capture').grid(row=3, column=0, sticky='ew', pady=5)
        ttk.Label(left, text='저장 자세 · 관절 각도와 XYZ를 함께 기록').grid(row=4, column=0, sticky='w', pady=(4, 3))
        self.poses = ttk.Treeview(left, columns=('name',), show='headings', height=8, selectmode='browse')
        self.poses.heading('name', text='자세 이름')
        self.poses.column('name', width=260, stretch=True)
        self.poses.grid(row=5, column=0, sticky='nsew')
        self.poses.bind('<<TreeviewSelect>>', self._select_pose)
        ttk.Label(left, textvariable=self.pose_detail, wraplength=320).grid(row=6, column=0, sticky='w', pady=5)
        self._button(left, '선택 자세로 이동 시험', self.test_pose, 'test_pose').grid(row=7, column=0, sticky='ew')
        self._button(left, '선택 자세 삭제', self.delete_pose, edit=True).grid(row=8, column=0, sticky='ew', pady=(4, 0))
        self._button(left, '관절 0° 자세로 복귀', self.home, 'home').grid(row=9, column=0, sticky='ew', pady=(8, 0))
        notebook = ttk.Notebook(right)
        notebook.pack(fill='both', expand=True)
        editor = ttk.Frame(notebook, padding=9)
        assembly = ttk.Frame(notebook, padding=15)
        notebook.add(editor, text='2  부품 시퀀스')
        notebook.add(assembly, text='3  조립 실행')
        editor.columnconfigure(0, weight=1)
        editor.rowconfigure(1, weight=1, minsize=100)
        chooser = ttk.Frame(editor)
        chooser.grid(row=0, column=0, sticky='ew', pady=(0, 6))
        self.sequence_combo = ttk.Combobox(chooser, textvariable=self.sequence, state='readonly', width=30)
        self.sequence_combo.pack(side='left', fill='x', expand=True)
        self.sequence_combo.bind('<<ComboboxSelected>>', lambda _event: self._refresh_steps())
        self.editors.append(self.sequence_combo)
        ttk.Label(chooser, text='이동 속도').pack(side='left', padx=(12, 4))
        speed = ttk.Spinbox(chooser, from_=1, to=100, width=5, textvariable=self.speed)
        speed.pack(side='left')
        self.editors.append(speed)
        table = ttk.Frame(editor)
        table.grid(row=1, column=0, sticky='nsew')
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        self.steps = ttk.Treeview(table, columns=('number', 'kind', 'label', 'speed'), show='headings', height=8, selectmode='browse')
        for key, title, width in [('number', '#', 35), ('kind', '동작', 65), ('label', '등록 내용', 330), ('speed', '속도', 55)]:
            self.steps.heading(key, text=title)
            self.steps.column(key, width=width, stretch=key == 'label')
        self.steps.grid(row=0, column=0, sticky='nsew')
        scroll = ttk.Scrollbar(table, orient='vertical', command=self.steps.yview)
        scroll.grid(row=0, column=1, sticky='ns')
        self.steps.configure(yscrollcommand=scroll.set)
        edits = ttk.Frame(editor)
        edits.grid(row=2, column=0, sticky='ew', pady=5)
        self._button(edits, '+ 선택 자세', self.add_move, edit=True).pack(side='left')
        self._button(edits, '↑', lambda: self.reorder(-1), edit=True, width=3).pack(side='left', padx=(8, 2))
        self._button(edits, '↓', lambda: self.reorder(1), edit=True, width=3).pack(side='left')
        self._button(edits, '삭제', self.delete_step, edit=True).pack(side='left', padx=4)
        self._button(edits, '선택 이동 속도 적용', self.apply_speed, edit=True).pack(side='right')
        grip = ttk.LabelFrame(editor, text='집게 동작 등록 · 숫자는 힘이나 mm가 아닙니다', padding=6)
        grip.grid(row=3, column=0, sticky='ew', pady=4)
        for label, variable in [('목표', self.grip_value), ('예상 읽힘 최소', self.grip_low), ('최대', self.grip_high)]:
            ttk.Label(grip, text=label).pack(side='left', padx=(3, 3))
            entry = ttk.Spinbox(grip, from_=0, to=100, width=4, textvariable=variable)
            entry.pack(side='left')
            self.editors.append(entry)
        self._button(grip, '+ 집게', self.add_grip, edit=True).pack(side='right')
        second = ttk.Frame(editor)
        second.grid(row=4, column=0, sticky='ew', pady=3)
        self._button(second, '집게만 시험', self.test_grip, 'test_grip').pack(side='left')
        self._button(second, '읽힘 범위 = 현재 ±3', self.use_grip_reading, edit=True).pack(side='left', padx=4)
        self._button(second, '+ 대기', self.add_wait, edit=True).pack(side='right')
        wait = ttk.Spinbox(second, from_=0, to=30, increment=.5, width=4, textvariable=self.wait_seconds)
        wait.pack(side='right', padx=3)
        self.editors.append(wait)
        ttk.Label(second, text='초').pack(side='right')
        run = ttk.Frame(editor)
        run.grid(row=5, column=0, sticky='ew', pady=(6, 0))
        self._button(run, '선택 단계 시험', self.test_step, 'test_step').pack(side='left', fill='x', expand=True)
        self._button(run, '이 시퀀스 실행', self.run_sequence, 'run_sequence').pack(side='left', fill='x', expand=True, padx=(6, 0))
        ttk.Label(editor, text='첫 단계는 이동 자세로 등록하세요. 전체 실행은 그 시작 자세 근처에서만 시작합니다.', wraplength=650).grid(row=6, column=0, sticky='w', pady=(6, 0))
        ttk.Label(assembly, text='몸통 → 머리 → 왼팔 → 오른팔', style='Accent.TLabel').pack(anchor='w', pady=(0, 6))
        ttk.Label(assembly, text='부품은 6종입니다. 팔은 같은 종류라도 왼쪽·오른쪽 장착 시퀀스를 따로 등록합니다.', wraplength=640).pack(anchor='w', pady=(0, 6))
        body = ttk.Checkbutton(assembly, text='몸통을 거치대에서 팔레트에 놓는 시퀀스 포함', variable=self.include_body, command=self._assembly_changed)
        body.pack(anchor='w', pady=3)
        self.editors.append(body)
        for role, title, variable in [('head', '머리', self.head), ('left', '왼쪽 팔', self.left), ('right', '오른쪽 팔', self.right)]:
            row = ttk.Frame(assembly)
            row.pack(anchor='w', pady=3)
            ttk.Label(row, text=title, width=9).pack(side='left')
            combo = ttk.Combobox(row, textvariable=variable, state='readonly', width=48)
            combo.pack(side='left')
            combo.bind('<<ComboboxSelected>>', lambda _e: self._assembly_changed())
            self.assembly_combos[role] = combo
            self.editors.append(combo)
        self.assembly_info = tk.StringVar()
        ttk.Label(assembly, textvariable=self.assembly_info, wraplength=640, justify='left').pack(anchor='w', pady=8)
        self._button(assembly, '선택 조합으로 조립 실행', self.run_assembly, 'run_assembly').pack(anchor='w', fill='x', pady=4)
        ttk.Label(assembly, text='각 시퀀스는 공통 대기 자세에서 시작하고 같은 자세로 끝내세요.\n장착·집게·이탈 동작은 등록한 순서대로 실행합니다.\n누락된 시퀀스나 연결되지 않는 시작·종료 자세는 실행하지 않습니다.', wraplength=640).pack(anchor='w', pady=6)
        progress = ttk.Frame(shell)
        progress.grid(row=4, column=0, sticky='ew', pady=(9, 3))
        ttk.Label(progress, textvariable=self.progress_text).pack(side='left')
        self.progress = ttk.Progressbar(progress, mode='determinate', length=230)
        self.progress.pack(side='right')
        self.log = tk.Text(shell, height=4, wrap='word', state='disabled', font=('맑은 고딕', 9), bg='#f6f7f8', relief='flat')
        self.log.grid(row=5, column=0, sticky='ew', pady=3)
        ttk.Label(shell, textvariable=self.project_label, foreground='#555555').grid(row=6, column=0, sticky='w')

    def report(self, text):
        self.log.configure(state='normal')
        self.log.insert('end', time.strftime('%H:%M:%S')+'  '+str(text)+'\n')
        self.log.see('end')
        self.log.configure(state='disabled')

    def fail(self, exc):
        self.report(str(exc))
        messagebox.showerror('확인 필요', str(exc), parent=self.root)

    def _sequence_id(self):
        return self._choice_id(self.sequence_combo, self.sequence_ids)

    @staticmethod
    def _choice_id(combo, keys):
        index = combo.current()
        if not 0 <= index < len(keys):
            raise ValueError('실행할 시퀀스를 목록에서 선택하세요.')
        return keys[index]

    def _route_labels(self, keys, include_part=False):
        # Numbered labels stay unique even when imported names/IDs contain the
        # same text. Selection always resolves by index to ID, never by name.
        labels = []
        for index, key in enumerate(keys):
            route = self.data['sequences'][key]
            name = route['name']
            if include_part:
                name = PARTS[route['part']]+' · '+name
            labels.append('{} . {} [{}]'.format(index+1, name, key))
        return labels

    def _selected_pose(self):
        selection = self.poses.selection()
        if not selection:
            raise ValueError('저장 자세를 먼저 선택하세요.')
        return selection[0]

    def _selected_step(self):
        selection = self.steps.selection()
        if not selection:
            raise ValueError('시퀀스에서 단계를 선택하세요.')
        return int(selection[0])

    def _speed(self):
        value = int(self.speed.get())
        if not 1 <= value <= 100:
            raise ValueError('속도는 1~100입니다.')
        return value

    def _dirty(self):
        self.dirty = True
        self.project_label.set(('연습 파일 · ' if self.demo else '')+str(self.path)+'  • 저장 필요')
        self._refresh_steps()

    def _refresh_lists(self):
        try:
            selected = self._sequence_id()
        except ValueError:
            selected = None
        self.poses.delete(*self.poses.get_children())
        for key, point in self.data['poses'].items():
            self.poses.insert('', 'end', iid=key, values=(point['name'],))
        self.sequence_ids = list(self.data['sequences'])
        self.sequence_combo.configure(values=self._route_labels(self.sequence_ids))
        self.sequence_combo.current(self.sequence_ids.index(selected) if selected in self.sequence_ids else 0)
        self.project_label.set(('연습 파일 · ' if self.demo else '')+str(self.path)+('  • 저장 필요' if self.dirty else ''))
        choices = self.data.get('assembly', {})
        for role, parts, side in [('head', ('H1', 'H2'), None),
                                  ('left', ('A1', 'A2', 'A3'), 'left'),
                                  ('right', ('A1', 'A2', 'A3'), 'right')]:
            keys = [key for key, route in self.data['sequences'].items()
                    if route['part'] in parts and route['side'] == side]
            self.assembly_ids[role] = keys
            combo = self.assembly_combos[role]
            combo.configure(values=self._route_labels(keys, include_part=True))
            combo.current(keys.index(choices[role]))
        self.include_body.set(choices.get('include_body', True))
        self._refresh_steps()

    def _refresh_steps(self):
        self.steps.delete(*self.steps.get_children())
        rows = self.data['sequences'][self._sequence_id()]['steps']
        for index, step in enumerate(rows):
            if step['kind'] == 'move':
                label = self.data['poses'].get(step['pose'], {}).get('name', '등록되지 않은 자세')
                kind, speed = '자세 이동', step['speed']
            elif step['kind'] == 'grip':
                label = '{} · 목표 {} / 읽힘 {}~{}'.format(step.get('label', '집게'), step['value'], step['expect_min'], step['expect_max'])
                kind, speed = '집게', step['speed']
            else:
                label, kind, speed = str(step['seconds'])+'초', '대기', '—'
            self.steps.insert('', 'end', iid=str(index), values=(index+1, kind, label, speed))
        self._assembly_summary()

    def _select_pose(self, _event=None):
        if not self.poses.selection():
            return
        point = self.data['poses'][self.poses.selection()[0]]
        self.pose_name.set(point['name'])
        self.pose_detail.set('J: '+', '.join('{:.1f}'.format(x) for x in point['angles'])+'\nXYZ: '+', '.join('{:.1f}'.format(x) for x in point['coords'][:3]))

    def connect(self):
        if self.client:
            return
        try:
            if not self.demo and self.data.get('simulation'):
                raise ValueError('연습 파일은 실제 로봇에 사용할 수 없습니다.')
            self.client = DemoClient(self.events, self.root.after) if self.demo else RemoteClient(self.events, self.host, self.remote)
            self.status.set('연결 중 · 자동 이동 없음')
            self._update_controls()
        except Exception as exc:
            self.client = None
            self.fail(exc)

    def send(self, op, callback=None, **payload):
        if not self.client or not self.connected:
            return
        ident = uuid.uuid4().hex
        if op != 'ping':
            self.pending[ident] = {'op': op, 'callback': callback}
        self.client.send(dict(id=ident, op=op, **payload))
        self._update_controls()

    def refresh(self):
        selection = self.poses.selection()
        target = copy.deepcopy(self.data['poses'].get(selection[0])) if selection else None
        def observed(snapshot):
            if target is None:
                return
            angles, coords = snapshot.get('angles'), snapshot.get('coords')
            if any(not isinstance(values, (list, tuple)) or len(values) != 6 or
                   any(type(x) not in (int, float) or not math.isfinite(x) for x in values)
                   for values in (angles, coords)):
                raise ValueError('목표와 비교할 관절·좌표 응답이 없습니다.')
            delta = [a-b for a,b in zip(angles, target['angles'])]
            errors = dict(joint_error_deg=max(abs(x) for x in delta),
                          position_error_mm=math.sqrt(sum((a-b)**2 for a,b in zip(coords[:3], target['coords'][:3]))),
                          angle_error_deg=max(abs((a-b+180) % 360-180) for a,b in zip(coords[3:], target['coords'][3:])))
            self.progress_text.set('선택 목표 [{}] 대비 차이 · '.format(target['name'])+self._arrival_detail(errors))
            self.report('목표 '+target['name']+' 대비: '+self._arrival_detail(errors)+' · 저장 목표 변경 없음')
            self.report('관절 차이(현재−목표): '+', '.join('J{} {:+.2f}°'.format(i+1,d) for i,d in enumerate(delta)))
        self.send('snapshot', callback=observed)

    def _live(self, data):
        if not isinstance(data, dict):
            return
        # Failure observations are the last values read before stopping, not
        # a new snapshot after the stop. Keep them visible for diagnosis.
        if isinstance(data.get('observation'), dict):
            self._merge_live(data['observation'])
        # A completed run returns ordered per-step observations. Preserve the
        # newest known value of each field, including a grip-only final step.
        if isinstance(data.get('results'), list):
            for result in data['results']:
                self._merge_live(result)
        self._merge_live(data)
        self._render_live()

    def diagnose_position(self):
        def observed(data):
            if data.get('simulated'):
                self.progress_text.set('연습 모드 · 실제 정밀 설정은 조회하지 않음')
                return
            values = data.get('servo_position_register23')
            if not isinstance(values, list) or len(values) != 6 or data.get('consistent') is not True:
                raise ValueError('정밀 설정 응답이 일치하지 않거나 불완전합니다. 설정을 변경하지 않았습니다.')
            names = {0: '부드러운 동작', 4: '정밀 보정'}
            self.report('정밀 설정 읽힘: '+', '.join('J{} {}({})'.format(
                i+1, names.get(v, '기타 값'), v) for i,v in enumerate(values)))
            self.progress_text.set('정밀 설정 조회 완료 · 관절 '+str(values)+' · 설정 변경 없음')
        self.send('position_diagnostics', callback=observed)

    def _merge_live(self, data):
        if not isinstance(data, dict):
            return
        state = data.get('snapshot', data)
        if not isinstance(state, dict):
            return
        for key in ('angles', 'coords', 'gripper', 'fault', 'moving', 'gripper_moving',
                    'temperatures', 'enabled', 'mode'):
            if key in state:
                self.snapshot_data[key] = state[key]
        if 'mode' in state:
            self.mode = state['mode']

    def _render_live(self):
        state = self.snapshot_data
        if state.get('angles') is not None:
            self.live_pose.set('J1~J6  '+ '   '.join('{:.2f}°'.format(x) for x in state['angles']))
        coords = state.get('coords')
        self.live_detail.set('XYZ / 자세  {}   | 집게 {}   | 온도 {}'.format(
            ', '.join('{:.1f}'.format(x) for x in coords) if coords is not None else '—',
            state.get('gripper', '—'), state.get('temperatures') if state.get('temperatures') is not None else '미확인'))
        self.status.set(('연습 · ' if self.demo else '')+MODE_NAMES.get(self.mode, self.mode)+'  | 오류 '+str(state.get('fault', '—')))

    @staticmethod
    def _arrival_detail(data):
        keys = ('joint_error_deg', 'position_error_mm', 'angle_error_deg')
        if not all(type(data.get(key)) in (int, float) for key in keys):
            return ''
        return '관절 {:.2f}° · 로봇 보고 위치 {:.2f}mm · 방향 {:.2f}°'.format(
            *(data[key] for key in keys))

    @staticmethod
    def _failure_details(data):
        """Render captured evidence only; never infer a physical failure cause."""
        if not isinstance(data, dict):
            return []
        # The SSH worker wraps diagnostics in last_result; direct/demo events
        # may carry the same fields at the top level.
        nested = data.get('last_result')
        detail = dict(nested) if isinstance(nested, dict) else {}
        detail.update(data)
        lines = []
        context = detail.get('step_context')
        if isinstance(context, dict):
            index, total, label = (context.get(key) for key in ('index', 'total', 'label'))
            if type(index) is int and index > 0:
                position = str(index)
                if type(total) is int and total >= index:
                    position += '/'+str(total)
                lines.append('중단 단계 '+position+(' · '+label if isinstance(label, str) and label else ''))
            elif isinstance(label, str) and label:
                lines.append('중단 동작 · '+label)
        observation = detail.get('observation')
        if isinstance(observation, dict):
            arrival = TeachApp._arrival_detail(observation)
            if arrival:
                lines.append('정지 전 마지막 읽힘: '+arrival)
        grip = detail.get('gripper_observation')
        if not isinstance(grip, dict):
            return lines

        def finite(value):
            return type(value) in (int, float) and math.isfinite(value)

        def angles(value):
            return isinstance(value, (list, tuple)) and len(value) == 6 and all(finite(x) for x in value)

        phase = {'before_command': '집게 명령 전', 'monitoring': '집게 동작 중'}.get(grip.get('phase'), '집게')
        value = grip.get('actual')
        reading = str(value) if type(value) is int and 0 <= value <= 100 else '미확인'
        requested = grip.get('requested')
        request = '요청 {} · '.format(requested) if type(requested) is int and 0 <= requested <= 100 else ''
        elapsed = grip.get('elapsed_seconds')
        timing = ' · {:.2f}초'.format(elapsed) if finite(elapsed) and elapsed >= 0 else ''
        lines.append(phase+' 마지막 관측: '+request+'읽힘 '+reading+timing)
        anchor, current, delta = (grip.get(key) for key in ('anchor_angles', 'angles', 'joint_delta_deg'))
        if all(angles(values) for values in (anchor, current, delta)):
            changed = grip.get('changed_joints')
            joints = [i for i in range(1, 7) if isinstance(changed, list) and i in changed]
            if not joints:
                joints = list(range(1, 7))
            lines.append('관절 읽힘 변화(집게 직전→관측): '+', '.join(
                'J{} {:+.2f}° ({:.2f}°→{:.2f}°)'.format(i, delta[i-1], anchor[i-1], current[i-1])
                for i in joints))
        else:
            lines.append('이번 관측의 관절별 변화는 미확인입니다.')
        moving, limit = grip.get('arm_moving'), grip.get('arm_change_limit_deg')
        if type(moving) is int and moving in (0, 1):
            lines.append('팔 이동 응답: '+str(moving))
        if grip.get('guard_reason') == 'arm_pose_changed' and finite(limit):
            lines.append('관절 읽힘 변화가 중단 기준 {:.2f}°를 넘었습니다.'.format(limit))
        lines.append('관측값 기준이며 미세 보정·하중 변화·통신 이상 여부는 미확정입니다.')
        return lines

    def _poll(self):
        try:
            while True:
                token, event = self.events.get_nowait()
                if not self.client or token != self.client.token:
                    continue
                kind, data = event.get('event'), event.get('data') or {}
                if kind == 'pong':
                    continue
                if kind == 'ready':
                    self.connected = True
                    self.mode = data.get('mode', 'holding')
                    self._live(data)
                    self.report('연습 연결 준비 완료' if self.demo else '연결 완료. 아직 이동 명령을 보내지 않았습니다.')
                    self.send('snapshot')
                elif kind == 'disconnected':
                    self.connected = False
                    self.mode = 'disconnected'
                    self.pending.clear()
                    self.status.set(data.get('message', '연결 종료'))
                    self.report(self.status.get())
                    old, self.client = self.client, None
                    old.close()
                    if self.closing:
                        self.root.destroy()
                        return
                elif kind == 'progress':
                    self.progress.configure(maximum=max(1, data.get('total', 1)), value=data.get('index', 0))
                    self.progress_text.set('{} / {}  {}'.format(data.get('index', 0), data.get('total', 0), data.get('label', '')))
                elif kind == 'state':
                    self._live(data)
                elif kind == 'motion_observation':
                    self._live(data)
                    detail = self._arrival_detail(data)
                    if detail:
                        if data.get('arrival_policy') == 'controller_stopped_and_pose_stable':
                            self.progress_text.set('자세 안정 확인 {:.1f}/{:.1f}초 · 관측 {}회 · 오차는 참고용 · {}'.format(
                                data.get('stable_seconds', 0), data.get('required_stable_seconds', 1.),
                                data.get('stable_samples', 0), detail))
                        else:
                            self.progress_text.set('정지 확인 {}/3 · 오차는 참고용 · {}'.format(
                                data.get('settled_samples', 0), detail))
                elif kind in ('result', 'error'):
                    request = self.pending.pop(event.get('id'), {})
                    self._live(data)
                    if kind == 'error' or event.get('ok') is False:
                        message = data.get('message', event.get('message', '명령을 완료하지 못했습니다.'))
                        self.report(message)
                        for detail in self._failure_details(data):
                            self.report(detail)
                        self.status.set(('연습 · ' if self.demo else '')+str(message))
                        self.progress_text.set('미완료 · 자동 재개하지 않습니다')
                        if request.get('op') in ('run', 'move', 'grip', 'home', 'release_joint', 'hold_joint'):
                            self.mode = data.get('mode', 'blocked')
                    else:
                        if request.get('callback'):
                            try:
                                request['callback'](data if request.get('op') == 'position_diagnostics'
                                                    else data.get('snapshot', data))
                            except Exception as exc:
                                self.fail(exc)
                        if request.get('op') in ('run', 'move', 'grip', 'home'):
                            self.mode = data.get('mode', 'holding')
                            self._render_live()
                            self.progress_text.set('명령 완료 · 실제 부품 장착 상태를 확인하세요')
                            self.report('선택한 동작 완료. 실물 조립 판정은 별도입니다.')
                            detail = self._arrival_detail(data)
                            if detail:
                                self.report('정지 확인 · 목표 대비 오차(참고용): '+detail)
                        elif request.get('op') == 'stop':
                            self.mode = data.get('mode', 'blocked')
                            self._render_live()
                            self.report('정지 결과: '+json.dumps(data, ensure_ascii=False))
                        elif request.get('op') == 'hold':
                            message = ('관절 고정 응답 확인. 손으로 맞춘 위치를 목표로 저장하려면 '
                                       '지지를 유지한 채 현재 자세 저장을 누르세요. 아직 저장하지 않았습니다.')
                            self.progress_text.set('고정 응답 확인 · 의도한 목표 자세 별도 저장 필요')
                            self.report(data.get('message') or message)
                        elif request.get('op') in ('release_joint', 'hold_joint'):
                            joint = data.get('joint')
                            states = data.get('joint_states', [])
                            released = ['J'+str(i+1) for i, value in enumerate(states) if value != 1]
                            action = '풀기' if request['op'] == 'release_joint' else '고정'
                            if self.mode == 'holding' and not data.get('needs_hold', True):
                                message = 'J{} 고정 · 전체 관절 고정 확인 · 의도한 목표 자세 별도 저장 필요'.format(joint)
                            else:
                                remaining = ', '.join(released) if released else '미확인 관절'
                                message = 'J{} {} · {} 계속 받치세요 · 이동·저장 잠금'.format(joint, action, remaining)
                            self.progress_text.set(message)
                            self.report(message+' · 집게 변경 없음')
                elif kind == 'log':
                    self.report(data.get('message', ''))
                self._update_controls()
        except queue.Empty:
            pass
        if not self.closing or self.client:
            self.root.after(75, self._poll)

    def _heartbeat(self):
        if self.connected and self.client and not self.closing:
            self.send('ping')
        if not self.closing:
            self.root.after(2000, self._heartbeat)

    def _update_controls(self):
        idle = self.connected and not self.busy
        held = idle and self.mode == 'holding'
        permissions = dict(connect=self.client is None, disconnect=self.client is not None, joint_controls=True,
                           refresh=idle, position_diagnostics=held, release=held, hold=idle, capture=held,
                           test_pose=held, test_grip=held, test_step=held, home=held,
                           run_sequence=held, run_assembly=held, recover=idle)
        for joint in range(1, 7):
            permissions['release_joint_'+str(joint)] = idle and self.mode in ('holding', 'released')
            permissions['hold_joint_'+str(joint)] = idle
        for key, button in self.controls.items():
            button.configure(state='normal' if permissions[key] else 'disabled')
        self.stop_button.configure(state='normal' if self.connected else 'disabled')
        for widget in self.editors:
            state = 'disabled' if self.busy else ('readonly' if isinstance(widget, ttk.Combobox) else 'normal')
            widget.configure(state=state)

    def release(self):
        if messagebox.askokcancel('관절 풀기', '팔·손목·잡힌 부품을 모두 받쳤습니까?\nJ1~J6만 풉니다. 집게는 그대로 유지합니다.\n풀린 동안 계속 받치고, 위치를 맞춘 뒤 H로 고정하세요.', parent=self.root):
            self.send('release', supported=True)

    def hold(self):
        if messagebox.askokcancel('관절 고정', '팔·손목·부품을 받친 채 고정합니다.\n손으로 맞춘 위치를 목표로 남기려면 지지를 유지한 채 현재 자세 저장을 누르세요.\n저장 후 지지력을 천천히 줄여 실제 유지 여부를 확인하세요.', parent=self.root):
            self.send('hold', supported=True)

    def release_joint(self, joint):
        message = ('팔·손목·잡힌 부품을 모두 받쳤습니까?\n'
                   'J{}만 풉니다. 다른 관절과 집게 설정은 바꾸지 않습니다.\n'
                   '풀린 축은 계속 받치고, 조정 후 해당 축의 고정 또는 H 전체 고정을 누르세요.').format(joint)
        if messagebox.askokcancel('J{} 풀기'.format(joint), message, parent=self.root):
            self.send('release_joint', joint=joint, supported=True, simulation=self.demo)

    def hold_joint(self, joint):
        message = ('팔·손목·부품을 받친 채 J{}만 고정합니다.\n'
                   '다른 풀린 관절은 계속 받쳐주세요. 집게 설정은 바꾸지 않습니다.\n'
                   '모든 관절 고정이 확인되면 현재 자세 저장을 누를 수 있습니다.').format(joint)
        if messagebox.askokcancel('J{} 고정'.format(joint), message, parent=self.root):
            self.send('hold_joint', joint=joint, supported=True, simulation=self.demo)

    def show_joint_controls(self):
        self.joints_window.deiconify()
        self.joints_window.lift()

    def home(self):
        message = ('J1~J6 관절 각도를 모두 0°로 움직입니다. XYZ 원점 이동이 아닙니다.\n'
                   '팔이 펴져 손목이 베이스 기준 약 42cm 높이까지 올라갑니다.\n'
                   '팔·집게·배선 전체와 카메라·지지대 사이의 여유가 있고 손을 뺐습니까?\n'
                   '집게는 현재 상태를 유지합니다.')
        if self.demo:
            message = '[연습 전용 · 실제 로봇은 움직이지 않습니다]\n\n'+message
        if messagebox.askokcancel('관절 0° 자세 복귀', message, parent=self.root):
            self.send('home', confirmed=True, simulation=self.data.get('simulation', False))

    def capture(self):
        name = self.pose_name.get().strip()
        if not name:
            self.fail(ValueError('자세 이름을 입력하세요. 예: 몸통_집기 / 몸통_인출 / 팔레트_위'))
            return
        duplicate = next((key for key, p in self.data['poses'].items() if p['name'] == name), None)
        message = ('지금 위치를 목표 자세로 저장할까요?\n'
                   '손으로 맞춘 위치가 목표라면 저장이 끝날 때까지 그대로 지지하세요.\n'
                   '2초 이상 위치를 관측하고, 도중에 자세가 변하면 저장하지 않습니다.\n'
                   '저장 후 손을 천천히 떼고 상태 새로 읽기로 처짐을 확인하세요.\n'
                   '손을 뗀 뒤의 위치로 저장 목표를 자동 변경하지 않습니다.')
        if duplicate:
            message += ('\n\n같은 이름의 자세를 갱신하며, '
                        '이 자세를 참조하는 모든 시퀀스에 반영됩니다.')
        if not messagebox.askokcancel('목표 자세 저장', message, parent=self.root):
            return
        def captured(snapshot):
            candidate = copy.deepcopy(self.data)
            key = save_pose(candidate, name, snapshot, pose_id=duplicate)
            candidate['simulation'] = bool(self.demo)
            try:
                revision = save_project(self.path, candidate, expected_revision=self.file_revision)
            except Exception:
                self.progress_text.set('자세 저장 실패 · 기존 자세 유지')
                raise
            self.data, self.dirty, self.file_revision = candidate, False, revision
            self._refresh_lists()
            self.poses.selection_set(key)
            self.poses.see(key)
            self._select_pose()
            self.report('자세 저장: '+name)
            self.progress_text.set('목표 자세 저장 완료 · 손을 뗀 뒤 위치는 별도 확인' if not self.demo
                                   else '연습 자세 저장 완료 · 실물 안정성 미확인')
        self.progress_text.set('목표 자세 관측 중 · 현재 위치 유지 · 최대 15초')
        self.send('capture', callback=captured)

    def delete_pose(self):
        try:
            key = self._selected_pose()
            used = [LABELS.get(sid, sid) for sid, seq in self.data['sequences'].items()
                    if any(s.get('pose') == key for s in seq['steps'])]
            if used:
                raise ValueError('다음 시퀀스에서 사용 중입니다. 먼저 해당 단계를 삭제하세요: '+', '.join(used))
            if messagebox.askyesno('자세 삭제', self.data['poses'][key]['name']+' 자세를 삭제할까요?', parent=self.root):
                del self.data['poses'][key]
                self._dirty(); self._refresh_lists()
        except Exception as exc:
            self.fail(exc)

    def add_move(self):
        try:
            self._append(dict(kind='move', pose=self._selected_pose(), speed=self._speed()))
        except Exception as exc:
            self.fail(exc)

    def _grip(self):
        step = dict(kind='grip', label='집게 '+self.grip_value.get(), value=int(self.grip_value.get()),
                    speed=self._speed(), expect_min=int(self.grip_low.get()), expect_max=int(self.grip_high.get()))
        validate_step(step)
        return step

    def add_grip(self):
        try:
            self._append(self._grip())
        except Exception as exc:
            self.fail(exc)

    def add_wait(self):
        try:
            self._append(dict(kind='wait', seconds=float(self.wait_seconds.get()), label='대기'))
        except Exception as exc:
            self.fail(exc)

    def _append(self, step):
        validate_step(step)
        rows = self.data['sequences'][self._sequence_id()]['steps']
        rows.append(step)
        self._dirty()
        self.steps.selection_set(str(len(rows)-1))
        self.steps.see(str(len(rows)-1))

    def reorder(self, direction):
        try:
            index = self._selected_step()
            rows = self.data['sequences'][self._sequence_id()]['steps']
            other = index+direction
            if 0 <= other < len(rows):
                rows[index], rows[other] = rows[other], rows[index]
                self._dirty(); self.steps.selection_set(str(other))
        except Exception as exc:
            self.fail(exc)

    def delete_step(self):
        try:
            del self.data['sequences'][self._sequence_id()]['steps'][self._selected_step()]
            self._dirty()
        except Exception as exc:
            self.fail(exc)

    def apply_speed(self):
        try:
            step = self.data['sequences'][self._sequence_id()]['steps'][self._selected_step()]
            if step['kind'] not in ('move', 'grip'):
                raise ValueError('이동 또는 집게 단계를 선택하세요.')
            step['speed'] = self._speed(); self._dirty()
        except Exception as exc:
            self.fail(exc)

    def use_grip_reading(self):
        value = self.snapshot_data.get('gripper')
        if type(value) is int:
            self.grip_low.set(str(max(0, value-3))); self.grip_high.set(str(min(100, value+3)))
        else:
            self.fail(ValueError('먼저 현재 집게 상태를 읽어주세요.'))

    def confirm_run(self, title, steps):
        if not self.demo and self.data.get('simulation'):
            raise ValueError('연습 파일은 실제 로봇에 사용할 수 없습니다.')
        text = '{}\n총 {}단계 · 이동 {} / 집게 {}\n\n'.format(title, len(steps), sum(s['kind']=='move' for s in steps), sum(s['kind']=='grip' for s in steps))
        text += '\n'.join('{}  {}'.format(i+1, s.get('label', s['kind'])) for i, s in enumerate(steps[:10]))
        if len(steps) > 10:
            text += '\n… 나머지 {}단계'.format(len(steps)-10)
        text += '\n\n팔 전체·집게·부품·배선의 경로가 비어 있고 손을 뺐습니까?\n집게를 벌리는 단계에서는 부품이 받쳐져 있어야 합니다.\n전체 실행은 첫 이동 자세 근처에서 시작합니다.'
        if self.demo:
            text = '[연습 전용 · 실제 로봇은 움직이지 않습니다]\n\n'+text
        return messagebox.askokcancel('실행할 동작 확인', text, parent=self.root)

    def _execute(self, steps, title, single=False):
        if not self.confirm_run(title, steps):
            return
        if not self.save_file(quiet=True):
            return
        self.progress.configure(value=0, maximum=len(steps))
        if single and steps[0]['kind'] != 'wait':
            step = dict(steps[0]); kind = step.pop('kind')
            self.send('grip' if kind == 'grip' else 'move', confirmed=True,
                      simulation=self.data.get('simulation', False), **step)
        else:
            self.send('run', steps=steps, confirmed=True, simulation=self.data.get('simulation', False))

    def test_pose(self):
        try:
            point = self.data['poses'][self._selected_pose()]
            self._execute([dict(kind='move', label=point['name'], angles=point['angles'], coords=point['coords'], speed=self._speed())], '선택 자세로 이동', True)
        except Exception as exc:
            self.fail(exc)

    def test_grip(self):
        try:
            self._execute([self._grip()], '집게만 시험', True)
        except Exception as exc:
            self.fail(exc)

    def test_step(self):
        try:
            selected = self._selected_step()
            rows = resolve_sequence(self.data, self._sequence_id())
            if rows[selected]['kind'] == 'wait':
                raise ValueError('대기 단계는 앞뒤 이동을 포함한 시퀀스 실행에서 확인하세요.')
            self._execute([rows[selected]], '선택 단계 시험', True)
        except Exception as exc:
            self.fail(exc)

    def run_sequence(self):
        try:
            sid = self._sequence_id()
            self._execute(resolve_sequence(self.data, sid), self.data['sequences'][sid]['name'])
        except Exception as exc:
            self.fail(exc)

    def _assembly_ids(self):
        return tuple(self._choice_id(self.assembly_combos[role], self.assembly_ids[role])
                     for role in ('head', 'left', 'right'))

    def _assembly_changed(self):
        head, left, right = self._assembly_ids()
        self.data['assembly'] = dict(head=head, left=left, right=right, include_body=self.include_body.get())
        self._dirty()

    def _assembly_summary(self):
        if not hasattr(self, 'assembly_info'):
            return
        head, left, right = self._assembly_ids()
        names = (['BODY'] if self.include_body.get() else [])+[head, left, right]
        lines = []
        for sid in names:
            count = len(self.data['sequences'].get(sid, {}).get('steps', []))
            name = self.data['sequences'][sid]['name']+' ['+sid+']'
            lines.append('{}: {}단계'.format(name, count) if count else name+': 미등록')
        self.assembly_info.set('\n'.join(lines))

    def run_assembly(self):
        try:
            head, left, right = self._assembly_ids()
            steps = build_assembly(self.data, head, left, right, include_body=self.include_body.get())
            self._execute(steps, '선택 조합 조립')
        except Exception as exc:
            self.fail(exc)

    def recover(self):
        if messagebox.askokcancel('상태 확인 후 재시작 준비', '팔·부품의 눌림이나 걸림을 해소했고 자세가 안정적입니까?\n32·33·34번 경로 오류 또는 오류 없는 정지 상태만 처리합니다.\n이전 시퀀스를 자동으로 다시 실행하지 않습니다.', parent=self.root):
            self.send('recover', confirmed=True)

    def stop(self):
        if self.connected:
            self.report('정지 요청. 응답을 기다리고 있습니다.')
            self.send('stop')

    def save_file(self, quiet=False):
        try:
            self.data['simulation'] = bool(self.demo)
            self.file_revision = save_project(self.path, self.data, expected_revision=self.file_revision)
            self.dirty = False
            self.project_label.set(('연습 파일 · ' if self.demo else '')+str(self.path))
            if not quiet:
                self.report('파일 저장 완료. 직전 파일은 .bak로 보관합니다.')
            return True
        except Exception as exc:
            self.fail(exc)
            return False

    def save_as(self):
        chosen = filedialog.asksaveasfilename(parent=self.root, title='등록 파일 저장', defaultextension='.json', filetypes=[('MOBOT 등록 파일', '*.json')], initialfile=self.path.name)
        if chosen:
            new_path = Path(chosen)
            if self.demo and not new_path.name.endswith('.demo.json'):
                new_path = new_path.with_name(new_path.stem+'.demo.json')
            # Choosing the same file must not bypass the external-change check.
            if new_path.resolve() == self.path.resolve():
                self.save_file()
                return
            try:
                revision = project_revision(new_path)
                if revision is not None and not messagebox.askyesno(
                        '다른 이름으로 저장', '기존 파일을 덮어쓸까요?\n'+str(new_path), parent=self.root):
                    return
                candidate = copy.deepcopy(self.data)
                candidate['simulation'] = bool(self.demo)
                revision = save_project(new_path, candidate, expected_revision=revision)
                self.path, self.data, self.file_revision = new_path, candidate, revision
                self.dirty = False
                self._refresh_lists()
                self.report('파일 저장 완료. 직전 파일은 .bak로 보관합니다.')
            except Exception as exc:
                self.fail(exc)

    def open_file(self):
        if self.dirty and not messagebox.askyesno('다른 등록 파일', '저장하지 않은 변경이 있습니다. 현재 변경을 버리고 다른 파일을 열까요?', parent=self.root):
            return
        chosen = filedialog.askopenfilename(parent=self.root, title='등록 파일 열기', filetypes=[('MOBOT 등록 파일', '*.json')])
        if chosen:
            try:
                data, revision = load_project_snapshot(Path(chosen))
                if bool(data.get('simulation')) != self.demo:
                    raise ValueError('연습 파일과 실제 등록 파일은 서로 다른 모드에서 열어야 합니다.')
                self.path, self.data, self.dirty = Path(chosen), data, False
                self.file_revision = revision
                self._refresh_lists()
            except Exception as exc:
                self.fail(exc)

    def disconnect(self):
        if self.client:
            if not self.connected:
                old, self.client = self.client, None
                old.close()
                self.pending.clear()
                self.status.set('연결 준비를 취소했습니다.')
                self._update_controls()
                return True
            if self.mode in ('released', 'fault_released') and not messagebox.askokcancel('관절이 풀려 있습니다', '팔과 부품을 받침에 안정적으로 지지했습니까?\n연결을 끊어도 자동으로 관절을 고정하지 않습니다.', parent=self.root):
                return
            if self.busy:
                if not messagebox.askokcancel('동작 중 연결 해제', '현재 동작을 정지하고 연결을 종료할까요?', parent=self.root):
                    return
                self.send('stop')
            self.send('disconnect')
            token = self.client.token
            self.root.after(6000, lambda: self._force_disconnect(token))
            return True
        return False

    def _force_disconnect(self, token):
        if self.client and self.client.token == token:
            self.client.close()

    def close(self):
        if self.dirty:
            answer = messagebox.askyesnocancel('프로그램 종료', '변경한 등록 파일을 저장할까요?', parent=self.root)
            if answer is None or answer and not self.save_file():
                return
        if self.client:
            if not self.disconnect():
                return
            if not self.client:
                self.root.destroy()
                return
            self.closing = True
            self.status.set('정지·연결 종료 응답을 기다리는 중')
        else:
            self.root.destroy()


def main():
    parser = argparse.ArgumentParser(description='MOBOT 자세 등록·시퀀스·조립 실행 화면')
    parser.add_argument('--project', type=Path, default=Path.home()/'MOBOT'/'assembly-poses.json')
    parser.add_argument('--host', default='mycobot')
    parser.add_argument('--remote', default='/home/er/.local/state/mobot/teach-studio-20261203/teach_worker.py')
    parser.add_argument('--demo', action='store_true', help='로봇·SSH를 사용하지 않는 별도 연습 파일')
    args = parser.parse_args()
    root = tk.Tk()
    try:
        TeachApp(root, args.project, args.host, args.remote, args.demo)
    except Exception as exc:
        messagebox.showerror('시작할 수 없습니다', str(exc), parent=root)
        root.destroy()
        return 1
    root.mainloop()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
