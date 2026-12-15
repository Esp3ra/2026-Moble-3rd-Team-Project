"""Press-and-hold joint teaching panel; never auto-connects or auto-enables torque."""
from datetime import datetime
import json
import threading
import time
import tkinter as tk
from tkinter import ttk, filedialog
from jog_profile import observed_step


class ManualPanel:
    def __init__(self, app, notebook):
        self.app = app
        self.active = False
        self.saved = None
        self.allowed = tk.BooleanVar(value=False)
        self.held=threading.Event()
        self.heartbeat=time.monotonic()
        self.pressed_button=None
        self.prepare_generation=0
        self.reported_fault=None
        self.thermal_waiting=False
        self.next_thermal_read=0.
        self.step=tk.StringVar(value='축별 검증값')
        self.single=tk.BooleanVar(value=False)
        self.smooth_trial=tk.BooleanVar(value=True)
        self.smooth_range=tk.StringVar(value='10')
        self.j1_speed=tk.StringVar(value='1')
        self.j1_profile=tk.BooleanVar(value=False)
        self.mode_text=tk.StringVar()
        self.single_active=False
        self.ready_text=tk.StringVar(value='클릭 1회 / 누름 유지 선택 · 저속 미세조정')
        self.window_range = None
        self.range_text = tk.StringVar(value='이동 범위 미설정')
        self.position = tk.StringVar(value='장치 연결 후 현재 각도를 조회하세요.')
        self.saved_text = tk.StringVar(value='저장된 수동 자세 없음')
        self.q = [tk.StringVar(value='—') for _ in range(6)]
        self.buttons = []
        self.frame = ttk.Frame(notebook, padding=10)
        ttk.Style(app.root).configure('Jog.TButton',padding=(9,1))
        ttk.Style(app.root).configure('Joint.TLabel',font=('맑은 고딕',-30,'bold'))
        ttk.Style(app.root).configure('Joint.TButton',font=('맑은 고딕',-36,'bold'),padding=(12,3))
        ttk.Style(app.root).configure('JogMode.TLabel',font=('맑은 고딕',-20,'bold'),foreground='#154c83')
        notebook.add(self.frame, text='관절 미세조정')
        ttk.Label(self.frame, textvariable=self.ready_text,wraplength=740).pack(anchor='w',pady=(0,6))
        settings=ttk.Frame(self.frame); settings.pack(fill='x')
        ttk.Label(settings,text='클릭 이동 각도').pack(side='left')
        self.click_angle=ttk.Combobox(settings,textvariable=self.step,state='readonly',width=11,
                     values=('축별 검증값','0.5','1','1.5','2','2.5','3','5','10'))
        self.click_angle.pack(side='left',padx=6)
        ttk.Label(settings,text='누름 최대').pack(side='left',padx=(8,0))
        self.hold_range=ttk.Combobox(settings,textvariable=self.smooth_range,state='readonly',width=3,
                     values=('5','10'))
        self.hold_range.pack(side='left',padx=6)
        ttk.Label(settings,text='°').pack(side='left')
        ttk.Label(settings,text='J1 속도 단계').pack(side='left',padx=(8,0))
        self.speed_choice=ttk.Combobox(settings,textvariable=self.j1_speed,state='readonly',width=2,values=('1','2'))
        self.speed_choice.pack(side='left',padx=6)
        modes=ttk.Frame(self.frame); modes.pack(fill='x')
        self.mode_buttons=[]
        for label,value in (('클릭 1회 이동',True),('누르는 동안 이동',False)):
            button=ttk.Radiobutton(modes,text=label,variable=self.single,value=value)
            button.pack(side='left',padx=(0,12));self.mode_buttons.append(button)
        profile_row=ttk.Frame(self.frame);profile_row.pack(fill='x',pady=(3,0))
        self.profile_choice=ttk.Checkbutton(profile_row,text='J1 개선 모드 · 10°',
                                          variable=self.j1_profile,command=self.toggle_j1_profile)
        self.profile_choice.pack(side='left')
        ttk.Label(profile_row,text='방향 보정·감속 / 해제 시 복구',wraplength=420).pack(side='left',padx=8)
        ttk.Label(self.frame,textvariable=self.mode_text,style='JogMode.TLabel',
                  wraplength=740).pack(anchor='w',pady=(2,4))
        ttk.Label(self.frame,text='J1 속도 1/2 비교 가능 · J2~J6 속도 1 · 설정 변경만으로는 이동하지 않음',
                  wraplength=740).pack(anchor='w')
        ttk.Label(self.frame,text='기존 클릭 검증값: J1/J5 2.5° · J2/J3 1.5° · J4 2° · J6 −2°/+1.5°',wraplength=740).pack(anchor='w')
        grid = ttk.Frame(self.frame); grid.pack(fill='x')
        for col in (1,5):grid.columnconfigure(col,weight=1,uniform='angle')
        for i in range(6):
            row=i%3
            start_col=4*(i//3)
            ttk.Label(grid,text=f'J{i+1}',width=3,style='Joint.TLabel').grid(
                row=row,column=start_col,sticky='w',padx=(12 if start_col else 0,0))
            ttk.Label(grid,textvariable=self.q[i],anchor='center',style='Joint.TLabel').grid(
                row=row,column=start_col+1,sticky='ew')
            for col, sign, label in ((2,-1,'−'),(3,1,'+')):
                button = ttk.Button(grid, text=label, width=3, style='Joint.TButton')
                button.grid(row=row,column=start_col+col,padx=3,pady=1)
                button.bind('<ButtonPress-1>',lambda e,a=i,s=sign:self.press(a,s,e.widget))
                button.bind('<ButtonRelease-1>',self.release)
                button.bind('<Leave>',self.release)
                button.bind('<KeyPress-space>',lambda e:'break')
                button.bind('<KeyPress-Return>',lambda e:'break')
                self.buttons.append(button)
        ttk.Label(self.frame, textvariable=self.position, wraplength=740).pack(fill='x', pady=4)
        row = ttk.Frame(self.frame); row.pack(fill='x')
        ttk.Button(row,text='자세 유지 ON',command=lambda:app._robot_action('hold')).pack(side='left')
        ttk.Button(row,text='RELEASE',command=lambda:app._robot_action('release')).pack(side='left',padx=4)
        ttk.Button(row,text='STOP · Esc',style='Stop.TButton',command=app._stop).pack(side='right')
        ttk.Label(self.frame,text='토크 ON 상태에서 바로 ± 조작 · 작업 범위·경로 확인 없음',wraplength=740).pack(fill='x',pady=6)
        row=ttk.Frame(self.frame); row.pack(fill='x')
        ttk.Button(row,text='현재 자세 저장',style='Jog.TButton',command=self.capture).pack(side='left')
        ttk.Button(row,text='불러오기',style='Jog.TButton',command=self.load).pack(side='left',padx=4)
        ttk.Button(row,text='저장 자세 → 집는 위치',style='Jog.TButton',command=self.use_pick).pack(side='left',padx=4)
        ttk.Button(self.frame,text='현재 좌표 읽기 → 보정 X/Y 입력',style='Jog.TButton',command=self.calibration_xy).pack(fill='x',pady=4)
        ttk.Label(self.frame,textvariable=self.saved_text,wraplength=740).pack(fill='x')
        ttk.Label(self.frame,text='버튼 밖·창 전환 시 정지 · 연결 이상·다른 관절 변동 시 정지',
                  foreground='#637287',wraplength=740).pack(fill='x',pady=4)
        notebook.bind('<<NotebookTabChanged>>',self.tab_changed,add='+')
        app.root.bind('<FocusOut>',self.focus_out,add='+')
        app.root.bind('<ButtonRelease-1>',self.release,add='+')
        for variable in (self.single,self.step,self.smooth_range,self.j1_speed):
            variable.trace_add('write',self.mode_changed)
        self.mode_changed()

    def mode_changed(self,*unused):
        single=self.single.get()
        profile=self.j1_profile.get()
        armed=bool(self.app.robot and self.app.robot.j1_profile_enabled)
        text=(f'현재: 클릭 모드 · {self.step.get()}° 한 번 이동 · 짧게 클릭 후 손 떼기' if single
              else f'현재: 누름 모드 · 최대 {self.smooth_range.get()}° · 누르다 떼면 멈춤')
        if single and self.step.get()=='축별 검증값':text='현재: 클릭 모드 · 축별 검증 각도 한 번 이동 · 짧게 클릭 후 손 떼기'
        if profile:text='J1 개선 모드 · 10° 한 번 이동' if single else 'J1 개선 모드 · 최대 10° · 떼면 정지'
        self.mode_text.set(text)
        self.click_angle.configure(state='readonly' if single and not self.active and not profile else 'disabled')
        self.hold_range.configure(state='readonly' if not single and not self.active and not profile else 'disabled')
        self.speed_choice.configure(state='disabled' if self.active or profile else 'readonly')
        self.profile_choice.state(['disabled' if self.active or self.app.busy else '!disabled'])
        for button in self.mode_buttons:button.state(['disabled' if self.active else '!disabled'])
        if not self.active:
            for index,button in enumerate(self.buttons):
                disabled=(profile and (self.app.busy or index>=2)) or (armed and not profile)
                button.state(['disabled' if disabled else '!disabled'])

    def toggle_j1_profile(self):
        selected=self.j1_profile.get()
        def action():
            self.app._idle();self.app._require_robot()
            adapter=self.app.robot
            self.allowed.set(False)
            self.prepare_generation+=1;generation=self.prepare_generation
            self.ready_text.set('J1 설정·자세 안정 확인 중' if selected else 'J1 원래 설정 복구 중')
            def job():
                adapter.reset_stop()
                if selected:return adapter.prepare_j1_profile(self.window_range)
                adapter.stop_fine_jog(wait=True)
                return adapter.prepare_fine_jog(self.window_range,reset_reference=True)
            def done(state):
                if generation!=self.prepare_generation:
                    adapter.j1_profile_close_requested.set()
                    return
                self.j1_profile.set(selected)
                if selected:
                    self.step.set('10');self.smooth_range.set('10');self.j1_speed.set('2')
                self.allowed.set(True);self.reported_fault=None
                self.app._show_state(state);self.mode_changed()
                message=('J1 개선 모드 준비 완료 · 임시 P20 · 10° 방향 보정·끝 감속' if selected
                         else 'J1 개선 모드 해제 · 원래 P15 복구 확인')
                self.ready_text.set(message);self.app._log(message)
            self.app._async(job,done)
            self.mode_changed()
        self.app._try(action)

    def disarm(self, clear_range=False):
        self.prepare_generation+=1
        self.allowed.set(False)
        self.held.clear()
        self.j1_profile.set(False)
        if self.app.robot and self.app.robot.j1_profile_enabled:
            self.app.robot.j1_profile_close_requested.set()
        self.ready_text.set('클릭 1회 / 누름 유지 선택 · 저속 미세조정')
        if clear_range:
            self.thermal_waiting=False
            if self.app.robot: self.app.robot.stop_fine_jog()
            self.window_range=None
            self.range_text.set('이동 범위 미설정')
            self.saved=None
            self.saved_text.set('저장된 수동 자세 없음')
            for q in self.q: q.set('—')
            self.position.set('장치 연결 후 현재 각도를 조회하세요.')

    def finish(self):
        self.active=False
        self.single_active=False
        self.held.clear()
        if self.pressed_button:
            try: self.pressed_button.grab_release()
            except tk.TclError: pass
            self.pressed_button=None
        for b in self.buttons: b.state(['!disabled','!pressed'])
        self.mode_changed()

    def show_state(self,state):
        if hasattr(self.app,'xy_teach'):
            self.app.xy_teach.show_state(state)
        for v,q in zip(self.q,state['angles']): v.set(f'{q:.2f}°')
        c=state['coords']
        sample=state.get('_angles_at',time.monotonic())
        age=max(0.,time.monotonic()-sample)
        notice=state.get('thermal_warning') or 'J4 70°C · 나머지 60°C 이상 2초면 정지 | 정상 5초 후 새 조작 가능'
        self.position.set(f"X {c[0]:.1f}  Y {c[1]:.1f}  Z {c[2]:.1f} mm · 각도 {age:.1f}초 전 조회\n온도: " +
                          ' / '.join(f'{t:g}' for t in state['temps'])+' °C\n'+notice)

    def permission(self):
        if not self.allowed.get():
            if self.active: self.app._stop()
            self.disarm()
            return
        def action():
            try:
                self.app._idle(); self.app._require_robot()
                self.allowed.set(False)
                self.prepare_generation+=1
                generation=self.prepare_generation
                self.ready_text.set('상태·토크 확인 중 · 아직 이동하지 않습니다')
                adapter=self.app.robot
                def done(state):
                    if generation!=self.prepare_generation:
                        adapter.stop_fine_jog()
                        return
                    self.allowed.set(True)
                    self.reported_fault=None
                    self.app._show_state(state)
                    self.ready_text.set('준비 완료 · 저속 미세조정 · 선택한 조작 방식 적용')
                    self.app.status.set('미세조정 준비 완료 · 클릭 1회 / 누름 유지 선택')
                def job():
                    adapter.stop_fine_jog(wait=True)
                    adapter.reset_stop()
                    return adapter.prepare_fine_jog(self.window_range,reset_reference=True)
                self.app._async(job,done)
            except Exception:
                self.allowed.set(False)
                raise
        self.app._try(action)

    def prepare(self):
        if self.app.busy or not self.app.robot: return
        if self.app.robot.released_by_app:
            self.disarm()
            self.ready_text.set('RELEASE 상태 · 자세 유지 ON 후 조작 가능')
            return
        self.window_range=None
        self.allowed.set(True)
        self.permission()

    def set_range(self):
        def action():
            self.app._idle(); self.app._require_robot()
            self.disarm()
            def done(state):
                from robot import coords_checked, workspace_checked
                c=coords_checked(state['coords'])
                bounds=((-281.45,281.45),(-281.45,281.45),(-70,412.67))
                self.window_range=workspace_checked([x for i,(lo,hi) in enumerate(bounds)
                                                    for x in (max(lo,c[i]-20),min(hi,c[i]+20))])
                self.range_text.set('현재 위치 중심 ±20mm 제한 적용 · 충돌 검사는 별도')
                self.app._log('수동 XYZ 범위: '+', '.join(f'{v:.1f}' for v in self.window_range)+' mm')
                self.app._show_state(state)
            self.app._async(self.app.robot.capture_state,done)
        self.app._try(action)

    def press(self,axis,sign,button=None):
        # Only a fresh pointer press starts a bounded target stream. No repeats.
        if self.app.busy or self.active or self.app.stop_pending.is_set():
            self.app.status.set('이전 동작 처리 중 · 추가 클릭은 예약하지 않습니다.')
            return 'break'
        def action():
            self.app._require_robot()
            adapter=self.app.robot
            if adapter.j1_profile_close_requested.is_set():
                raise RuntimeError('J1 원래 설정 복구 중입니다. 완료 후 조작하세요.')
            use_profile=self.j1_profile.get()
            if use_profile and (axis!=0 or not adapter.j1_profile_enabled):
                raise RuntimeError('J1 개선 모드를 준비한 뒤 J1 버튼으로 시험하세요.')
            smooth=self.smooth_trial.get()
            if adapter.released_by_app:
                raise RuntimeError('RELEASE 상태입니다. 자세 유지 ON을 먼저 누르세요.')
            if adapter.fine_jog is not None and adapter.fine_jog.fault:
                raise RuntimeError(adapter.fine_jog.fault+' · 원인 확인 후 현재 상태를 다시 조회하세요.')
            if adapter.fine_jog is None or adapter.fine_jog.closed.is_set():
                self.prepare()
                self.app.status.set('연결 상태 확인 중 · 완료 후 다시 눌러주세요.')
                return
            bounds=self.window_range[:] if self.window_range is not None else None
            try:
                speed_level=int(self.j1_speed.get()) if smooth and axis==0 else 1
                if speed_level not in (1,2):raise ValueError('J1 속도 단계는 1 또는 2입니다.')
                step=(float(self.smooth_range.get()) if smooth and not self.single.get() else
                      observed_step(axis,sign,adapter.simulate,adapter.host)
                      if self.step.get() in ('observed','축별 검증값') else float(self.step.get()))
                if use_profile:speed_level=2;step=10.;smooth=True
            except ValueError as exc:
                self.app.status.set(str(exc)); self.app._log(str(exc))
                return
            self.held.set()
            self.single_active=self.single.get()
            single_mode=self.single_active
            repeat=not self.single_active and not smooth
            pressed_at=time.monotonic()
            self.heartbeat=pressed_at
            self.app._invalidate_plan()
            watch=adapter.fine_jog
            mode=('저속 클릭 1회' if self.single_active else f'저속 누름 · 최대 {step:g}°') if smooth else ('클릭 1회' if self.single_active else '연속 누름')
            parameter='목표 증분' if self.single_active or smooth else '목표 여유'
            self.app.status.set(f'J{axis+1} {"+" if sign>0 else "−"} · {parameter} {step:g}° · {mode}')
            self.app._log(f'수동 {mode}: J{axis+1} {"+" if sign>0 else "−"} · {parameter} {step:g}° · 속도 단계 {speed_level}')
            def done(state):
                self.finish()
                self.app._show_state(state)
                result='전송 목표 오차 범위 내 정지 (2카운트)' if single_mode else '수동 이동 정지 확인'
                self.app.status.set(state.get('manual_pause',result+' · 다음 누름 대기'))
                if watch and watch.last_start_latency is not None:
                    self.app._log(f'버튼 누름→첫 명령 {watch.last_start_latency*1000:.0f}ms / STOP 처리 {watch.last_stop_latency*1000:.0f}ms · 실제 모터 응답 시간과 다름')
            def job():
                watch.on_report=lambda message:self.app.events.put(('log',None,message))
                watch.pending_start.set()
                # A press cancelled during reset_stop may never enter the jog
                # runner. Do not save the preceding hold's trace a second time.
                if smooth:adapter.last_smooth_trace=None
                try:
                    if self.held.is_set(): adapter.reset_stop(permit=self.held.is_set)
                    if smooth:
                        return adapter.jog_smooth_trial(axis,1 if sign>0 else 0,bounds,
                                  self.held.is_set,lambda:time.monotonic()-self.heartbeat<.8,pressed_at,step,speed_level,j1_profile=use_profile)
                    if repeat:
                        return adapter.jog_continuous(axis,1 if sign>0 else 0,bounds,
                                  self.held.is_set,lambda:time.monotonic()-self.heartbeat<.8,pressed_at,step)
                    return adapter.jog_hold(axis,1 if sign>0 else 0,bounds,
                                  self.held.is_set,lambda:time.monotonic()-self.heartbeat<.8,pressed_at,step,False)
                finally:
                    watch.pending_start.clear()
                    if smooth and getattr(adapter,'last_smooth_trace',None):
                        adapter.last_smooth_trace['input_mode']='click' if single_mode else 'hold'
                        folder=self.app.data_dir/('simulation' if adapter.simulate else 'real')/'motion-quality'
                        try:
                            folder.mkdir(parents=True,exist_ok=True)
                            path=folder/(datetime.now().strftime('%Y%m%d-%H%M%S-%f')+'.json')
                            path.write_text(json.dumps(adapter.last_smooth_trace,ensure_ascii=False,indent=2),encoding='utf-8')
                            self.app.events.put(('log',None,'움직임 비교 기록: '+str(path)))
                        except OSError as exc:
                            self.app.events.put(('log',None,'움직임 비교 기록 저장 실패: '+str(exc)))
            self.app._async(job,done)
            self.active=True
            self.mode_changed()
            self.pressed_button=button
            if button:
                button.grab_set()
                button.state(['pressed'])
            for b in self.buttons:
                if b is not button: b.state(['disabled'])
        self.app._try(action)
        return 'break'

    def release(self,event=None):
        if self.single_active: return
        if self.active and self.held.is_set():
            self.held.clear()
            # The jog worker owns STOP in its finally block. A second STOP
            # worker used to duplicate arm/gripper commands on every release.
            if self.app.robot: self.app.robot.cancel.set()
            self.app.status.set('누름 해제 · STOP 처리 중 · 토크 유지')
        return 'break' if event is not None and event.widget in self.buttons else None

    def capture(self):
        def action():
            self.app._idle(); self.app._require_robot()
            self.disarm()
            def done(state):
                self.saved=state
                folder=self.app.data_dir/('simulation' if state['simulated'] else 'real')/'manual-poses'
                folder.mkdir(parents=True,exist_ok=True)
                path=folder/(datetime.now().strftime('%Y%m%d-%H%M%S-%f')+'.json')
                record={'format':'manual-pose-v1','recorded_at':datetime.now().isoformat(),
                        'state':state,'note':'정지 상태 연속 조회; 카메라 보정과 파지 성공은 별도 검증'}
                with path.open('x',encoding='utf-8') as f: json.dump(record,f,ensure_ascii=False,indent=2,allow_nan=False)
                self.saved_text.set('저장: '+path.name)
                self.app._show_state(state)
                self.app._log(f'수동 자세 저장: {path}')
            self.app._async(self.app.robot.capture_state,done)
        self.app._try(action)

    def use_pick(self):
        def action():
            self.app._idle(); self.app._require_robot()
            if not self.saved: raise ValueError('현재 자세 저장을 먼저 누르세요.')
            if self.saved['simulated'] != self.app.robot.simulate: raise ValueError('장치 모드가 다른 자세입니다.')
            self.app.vars['pick'].set(', '.join(f'{v:.2f}' for v in self.saved['coords']))
            self.app._log('저장한 자세를 집는 위치에 복사했습니다. 이동 명령 없음.')
        self.app._try(action)

    def load(self):
        def action():
            from robot import coords_checked, angles
            self.app._idle()
            path=filedialog.askopenfilename(parent=self.app.root,title='저장한 수동 자세',
                                           filetypes=[('수동 자세 JSON','*.json')])
            if not path: return
            from pathlib import Path
            record=json.loads(Path(path).read_text(encoding='utf-8'))
            if record.get('format')!='manual-pose-v1': raise ValueError('수동 자세 저장 파일이 아닙니다.')
            state=record['state']
            coords_checked(state['coords']); angles(state['angles'])
            if type(state['simulated']) is not bool: raise ValueError('장치 모드 정보가 잘못됐습니다.')
            if state['simulated'] != (self.app.mode.get()=='모의장치'):
                raise ValueError('현재 장치 모드와 다른 자세입니다.')
            self.saved=state
            self.saved_text.set('불러옴: '+Path(path).name+' · 이동 없음')
            self.disarm()
        self.app._try(action)

    def calibration_xy(self):
        def action():
            self.app._idle(); self.app._require_robot()
            self.disarm()
            def done(state):
                coords = state['coords']
                binding = self.app.tool_teaching
                if binding:
                    from tool_geometry import normalize_taught_pose
                    coords = normalize_taught_pose(binding['reference_flange_coords'], coords,
                                                  binding['offset_local_mm'])
                    self.app._log(f"집게 길이 반영 보정점: X {coords[0]:.2f}, Y {coords[1]:.2f}, Z {coords[2]:.2f} mm · 이동 없음")
                self.app.cal_x.set(f"{coords[0]:.2f}")
                self.app.cal_y.set(f"{coords[1]:.2f}")
                self.app._show_state(state)
                self.app._log('보정 X/Y 입력 완료. 영상의 대응점과 집게 방향을 확인한 뒤 등록하세요.')
            self.app._async(self.app.robot.capture_state,done)
        self.app._try(action)

    def tab_changed(self,event=None):
        if self.app.notebook.select()!=str(self.frame):
            if self.active: self.app._stop()
            else: self.disarm()

    def refresh(self):
        adapter=self.app.robot
        device=getattr(adapter,'robot',None)
        if getattr(device,'timed_thermal_supported',False) is True:
            if device.thermal_warning:
                self.thermal_waiting=True
            if (self.thermal_waiting and adapter.connected and not self.active and not self.app.busy
                    and not self.app.stop_pending.is_set() and time.monotonic() >= self.next_thermal_read):
                self.next_thermal_read=time.monotonic()+.6
                def update(state):
                    if self.app.robot is not adapter:
                        return
                    self.show_state(state)
                    if state.get('thermal_warning'):
                        self.ready_text.set(state['thermal_warning'])
                        return
                    self.thermal_waiting=False
                    watch=adapter.fine_jog
                    if watch and watch.fault and '보호 정지' in watch.fault:
                        adapter.stop_fine_jog()
                        self.reported_fault=None
                    self.app.status.set('온도 정상 복귀 · 새 조작 가능')
                    self.ready_text.set('온도 정상 복귀 · 새 조작 가능')
                self.app._async(adapter.poll_thermal_recovery,update)
                return
        watch=self.app.robot.fine_jog if self.app.robot else None
        if not self.app.busy and self.j1_profile.get() and (not self.app.robot or not self.app.robot.j1_profile_enabled):
            self.j1_profile.set(False)
        if not self.active:self.mode_changed()
        if watch and not self.active:
            state,fault=watch.snapshot()
            if fault:
                self.show_state(state)
                if self.reported_fault != fault:
                    self.reported_fault=fault
                    self.disarm()
                    self.ready_text.set('미세조정 중단 · 장치 연결 상태 확인 필요')
                    self.app.status.set('미세조정 중단: '+fault)
                    self.app._log('미세조정 상태 조회 중단: '+fault)
                    if not self.app.robot.connected:
                        self.app.connection.set('연결 끊김 · 장치 연결 버튼으로 다시 연결하세요. 표시 각도는 마지막 조회값입니다.')
            else:
                self.show_state(state)
                mode='클릭 1회 이동' if self.single.get() else '연속 저속 · 떼면 STOP'
                if self.j1_profile.get():mode='J1 개선 모드 · 준비 완료 · 10° 비교'
                self.ready_text.set(mode+' · 토크 ON · 저속 미세조정' if state.get('enabled')==1
                                    else mode+' · 토크 OFF · 자세 유지 ON 필요')

    def focus_out(self,event=None):
        if self.active: self.app.root.after_idle(self.check_focus)

    def check_focus(self):
        if not self.app.closed and self.active and self.app.root.focus_displayof() is None:
            self.app._stop()
