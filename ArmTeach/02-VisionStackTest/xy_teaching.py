"""Explicit Cartesian teaching at a saved TCP height and orientation."""
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import threading
import tkinter as tk
from tkinter import ttk, filedialog

from robot import coords_checked, angles, Cancelled
from tool_geometry import tool_point, teaching_plane_error, normalize_taught_pose


class XYTeachingPanel:
    def __init__(self, app, notebook):
        self.app = app
        self.reference = None
        self.active = False
        self.cancel = threading.Event()
        self.step = tk.StringVar(value='2')
        self.reference_text = tk.StringVar(value='기준 자세 미설정 · 설정/불러오기는 이동하지 않습니다.')
        self.position = tk.StringVar(value='장치 연결 후 현재 상태를 조회하세요.')
        self.result = tk.StringVar(value='X/Y는 로봇 베이스 좌표축입니다. 화면 좌우와 다를 수 있습니다.')
        self.frame = ttk.Frame(notebook, padding=10)
        notebook.add(self.frame, text='높이 고정 XY')
        ttk.Label(self.frame, text='같은 높이·기울기로 X/Y 교시', style='Joint.TLabel').pack(anchor='w')
        ttk.Label(self.frame, text='실물 정확도 검증 중 · 앞선 축은 기다리고 뒤처진 축을 확인합니다.\n클릭 1회 = 선택 거리 1회 · 실제 높이/방향 이탈 시 정지', wraplength=740).pack(fill='x', pady=8)
        row = ttk.Frame(self.frame); row.pack(fill='x')
        ttk.Button(row, text='현재 자세를 기준으로', command=self.capture_reference).pack(side='left')
        ttk.Button(row, text='저장 자세를 기준으로', command=self.load_reference).pack(side='left', padx=6)
        ttk.Label(self.frame, textvariable=self.reference_text, wraplength=740).pack(fill='x', pady=8)
        ttk.Separator(self.frame).pack(fill='x')
        ttk.Label(self.frame, textvariable=self.position, wraplength=740).pack(fill='x', pady=10)
        row = ttk.Frame(self.frame); row.pack(fill='x')
        ttk.Label(row, text='한 번 이동').pack(side='left')
        for amount in ('1', '2', '5'):
            ttk.Radiobutton(row, text=amount+' mm', value=amount, variable=self.step).pack(side='left', padx=10)
        grid = ttk.Frame(self.frame); grid.pack(fill='x', pady=8)
        grid.columnconfigure(1, weight=1)
        self.buttons = {}
        for axis, label in enumerate(('X', 'Y')):
            ttk.Label(grid, text=label, style='Joint.TLabel').grid(row=axis, column=0, padx=10)
            for col, sign in ((1,-1), (2,1)):
                button = ttk.Button(grid, text=label+(' −' if sign<0 else ' +'), style='Joint.TButton',
                                    command=lambda a=axis,s=sign: self.move(a,s))
                button.grid(row=axis, column=col, sticky='ew', padx=6, pady=4)
                self.buttons[(axis,sign)] = button
        ttk.Label(self.frame, textvariable=self.result, wraplength=740).pack(fill='x', pady=6)
        ttk.Button(self.frame, text='현재 자세 저장 · 보정 XY 입력',
                   command=self.record_point).pack(fill='x', pady=6)
        ttk.Button(self.frame, text='STOP · Esc', style='Stop.TButton', command=app._stop).pack(fill='x')
        ttk.Label(self.frame, text='높이 표시는 로봇 기준 집기 중심 Z입니다. 책상 위 절대 높이가 아닙니다.\n'
                  '기준과 높이·방향이 2mm/2°보다 다르면 XY 이동을 시작하지 않습니다.\n'
                  '기준 설정은 카메라 보정점·검증 결과를 바꾸지 않습니다.',
                  wraplength=740, foreground='#637287').pack(fill='x', pady=10)
        notebook.bind('<<NotebookTabChanged>>', self.tab_changed, add='+')

    def finish(self):
        self.active = False

    def _binding(self):
        binding = self.app.tool_teaching
        if not binding:
            raise ValueError('집게 길이가 포함된 교시 기록을 먼저 불러오세요.')
        return deepcopy(binding)

    def set_reference(self, state, source):
        self.app._idle()
        coords = coords_checked(state['coords']); angles(state['angles'])
        if type(state.get('simulated')) is not bool or state['simulated'] != (self.app.mode.get()=='모의장치'):
            raise ValueError('현재 장치 모드와 다른 자세입니다.')
        binding = self._binding()
        offset = binding['offset_local_mm']
        point = tool_point(coords, offset)
        self.reference = {'coords':coords, 'angles':list(state['angles']), 'offset':offset,
                          'simulated':state['simulated'], 'source':source}
        self.reference_text.set(f'기준 TCP Z {point[2]:.2f} mm · 방향 '+
                                ' / '.join(f'{v:.2f}°' for v in coords[3:])+'\n'+source)
        self.app._log('높이 고정 XY 기준 설정 · 이동 없음: '+json.dumps(self.reference, ensure_ascii=False))

    def capture_reference(self):
        def action():
            self.app._idle(); self.app._require_robot(); self._binding()
            def done(state):
                self.set_reference(state, '현재 정지 자세')
                self.app._show_state(state)
            self.app._async(self.app.robot.capture_state, done)
        self.app._try(action)

    def load_reference(self):
        def action():
            self.app._idle(); self._binding()
            path = filedialog.askopenfilename(parent=self.app.root, title='높이/기울기 기준 수동 자세',
                                              filetypes=[('수동 자세 JSON','*.json')])
            if not path: return
            record = json.loads(Path(path).read_text(encoding='utf-8'))
            if record.get('format') != 'manual-pose-v1':
                raise ValueError('수동 자세 저장 파일이 아닙니다.')
            self.set_reference(record['state'], Path(path).name)
            self.position.set('기준 불러옴 · 현재 상태 조회 후 차이를 확인하세요. 이동 없음')
        self.app._try(action)

    def _reference(self):
        if self.reference is None: raise ValueError('먼저 높이·기울기 기준 자세를 설정하세요.')
        reference = deepcopy(self.reference)
        if reference['simulated'] != (self.app.mode.get()=='모의장치'):
            raise ValueError('장치 모드가 바뀌었습니다. 기준 자세를 다시 설정하세요.')
        if reference['offset'] != self._binding()['offset_local_mm']:
            raise ValueError('집게 길이가 바뀌었습니다. 기준 자세를 다시 설정하세요.')
        return reference

    def show_state(self, state):
        if self.reference is None: return
        try:
            ref = self._reference()
            point = tool_point(state['coords'], ref['offset'])
            dz, da = teaching_plane_error(ref['coords'], state['coords'], ref['offset'])
            self.position.set(f'현재 TCP X {point[0]:.2f}  Y {point[1]:.2f}  Z {point[2]:.2f} mm\n'
                              f'기준 높이 차이 {dz:+.2f} mm · 방향 차이 {da:.2f}°')
        except ValueError as exc:
            self.position.set(str(exc))

    def move(self, axis, sign):
        if self.app.busy or self.app.stop_pending.is_set():
            self.app.status.set('이전 동작 처리 중 · XY 클릭을 예약하지 않습니다.')
            return
        def action():
            self.app._idle(); self.app._require_robot()
            ref = self._reference()
            amount = float(self.step.get())
            if amount not in (1.,2.,5.): raise ValueError('이동량은 1/2/5mm 중 선택하세요.')
            if axis not in (0,1) or sign not in (-1,1): raise ValueError('XY 방향 오류')
            delta = [0.,0.]; delta[axis] = sign*amount
            adapter = self.app.robot
            self.app.manual.disarm()
            self.cancel.clear(); self.active = True
            def guard():
                if self.cancel.is_set(): raise Cancelled('XY 교시 STOP 요청')
            def job():
                adapter.last_xy_trace=None
                try:
                    adapter.stop_fine_jog(wait=True)
                    guard()
                    adapter.reset_stop(permit=lambda:not self.cancel.is_set())
                    return adapter.move_teaching_xy(ref['coords'],ref['offset'],*delta,guard=guard)
                finally:
                    trace=adapter.last_xy_trace
                    if trace:
                        from app import save_json
                        path=self.app.data_dir/('simulation' if adapter.simulate else 'real')/'xy-tests'/f'{datetime.now():%Y%m%d-%H%M%S-%f}.json'
                        save_json(path,trace)
                        self.app.events.put(('log',None,'XY 이동 기록: '+str(path)))
                        if trace.get('last_state'):
                            self.app.events.put(('xy_state',None,trace['last_state']))
            def done(value):
                self.finish()
                self.app._show_state(value['state'])
                text = f"XY 이동 조회 완료 · 높이 차이 {value['height_error_mm']:+.2f}mm · 실제 정렬은 영상/실물 확인"
                self.result.set(text); self.app.status.set(text)
                self.app._log('높이 고정 XY 결과: '+json.dumps(value,ensure_ascii=False))
            self.app.status.set(f"{'XY'[axis]} {sign*amount:+g}mm · 높이/방향 유지 교시")
            self.app._async(job,done)
        self.app._try(action)

    def record_point(self):
        def action():
            self.app._idle(); self.app._require_robot()
            ref = self._reference(); binding = self._binding()
            def done(state):
                dz,da = teaching_plane_error(ref['coords'],state['coords'],ref['offset'])
                if abs(dz)>1 or da>1:
                    raise ValueError(f'기준과 높이 {dz:+.2f}mm/방향 {da:.2f}° 차이 · 정렬 후 저장하세요.')
                coords = normalize_taught_pose(binding['reference_flange_coords'],state['coords'],ref['offset'])
                record = {'format':'manual-pose-v1', 'recorded_at':datetime.now().isoformat(),
                          'state':state, 'teaching_plane':ref, 'tool_geometry':binding,
                          'normalized_coords':coords, 'physical_alignment_verified':False}
                from app import save_json
                folder = self.app.data_dir/('simulation' if state['simulated'] else 'real')/'manual-poses'
                path = folder/f'{datetime.now():%Y%m%d-%H%M%S-%f}.json'
                save_json(path,record)
                self.app.manual.saved = state
                self.app.manual.saved_text.set('저장: '+str(path))
                self.app.cal_x.set(repr(coords[0])); self.app.cal_y.set(repr(coords[1]))
                self.app._show_state(state)
                self.app._log(f'높이 고정 교시 자세 저장: {path} · 정규화 XY {coords[:2]} · 보정점 자동 추가 없음')
            self.app._async(self.app.robot.capture_state,done)
        self.app._try(action)

    def tab_changed(self,event=None):
        if self.active and self.app.notebook.select()!=str(self.frame):
            self.app._stop()
