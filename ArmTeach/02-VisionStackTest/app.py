"""Markerless stacking experiment UI. Startup is a software simulation only."""
from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
from pathlib import Path
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, filedialog, simpledialog
from tkinter import font as tkfont
from datetime import datetime

import cv2
import numpy as np
from PIL import Image, ImageTk

from vision import Detector, Calibration
from runtime import CaptureWorker, PickGuard
from manual import ManualPanel
from xy_teaching import XYTeachingPanel
from server_control import start_pi_server
from robot import RobotAdapter, StackRecipe, plan_stack, run_plan, corrected_place, corrected_pick, plan_pick
from teaching_record import SCHEMA as TEACHING_SCHEMA, geometry_binding, parse_record

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "vision-stack-test"


def save_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    temp.replace(path)


def six_text(values):
    return ", ".join(f"{float(v):.2f}" for v in values)


def angle_delta(a, b):
    return (a - b + 180) % 360 - 180


class App:
    def __init__(self, root, data_dir=DATA):
        self.root = root
        # Use explicitly readable physical-pixel fonts with matching geometry.
        # 14px was too small on the operator's 175% Windows display.
        root.tk.call("tk", "scaling", 4/3)
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont", "TkCaptionFont", "TkSmallCaptionFont", "TkIconFont", "TkTooltipFont"):
            tkfont.nametofont(name, root=root).configure(family="맑은 고딕", size=-24)
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        log_dir=self.data_dir/'logs'
        log_dir.mkdir(parents=True,exist_ok=True)
        self.log_path=log_dir/(datetime.now().strftime('%Y%m%d-%H%M%S-%f')+'.log')
        self.log_error=None
        self.detector = Detector()
        self.worker = CaptureWorker(self.detector)
        self.robot = None
        self.events = queue.Queue()
        self.busy = False
        self.closed = False
        self.stack_index = 0
        self.reference = None
        self.reference_kind = "stack"
        self.tool_teaching = None
        self.pairs = []
        self.checks = []
        self.calibration_shape = None
        self.calibration_source = None
        self.selected_point = None
        self.selected_point_evidence = None
        self.selecting = False
        self.drag_start = None
        self.last_snapshot = {}
        self.last_result = None
        self.render_transform = (1., 0., 0.)
        self.image_handle = None
        self.pending_plan = []
        self.pending_target = None
        self.pending_config = None
        self.needs_reconcile = False
        self.stop_pending = threading.Event()
        self.active_mode = "모의장치"
        self.vars = {}
        self._build()
        self._demo()
        self._log('v5.19 · 자동 집기 상공 접근은 목표를 한 번만 보냅니다. 이동 중 STOP으로 멈출 수 있습니다.')
        self._log('온도 상한 2초 지속 시 정지 · 정상 5초 후 새 조작 가능 · 서보 자체 경보 즉시 정지')
        root.protocol("WM_DELETE_WINDOW", self._close)
        root.bind("<Escape>", lambda e: self._stop())
        self.tick_id = root.after(80, self._tick)

    def _build(self):
        r = self.root
        r.title("비전 쌓기 시험 · myCobot 280")
        r.geometry("2200x1500")
        r.minsize(1800, 1280)
        style = ttk.Style()
        style.theme_use("clam")
        style.configure(".", font=("맑은 고딕", -24))
        style.configure("TButton", padding=(9, 5))
        style.configure("Title.TLabel", font=("맑은 고딕", -36, "bold"))
        style.configure("Stop.TButton", foreground="white", background="#b52c3d", font=("맑은 고딕", -28, "bold"))
        style.configure("Treeview", rowheight=38)
        shell = ttk.Frame(r, padding=12)
        shell.pack(fill="both", expand=True)
        top = ttk.Frame(shell)
        top.pack(fill="x")
        ttk.Label(top, text="비전 쌓기 시험", style="Title.TLabel").pack(side="left")
        self.mode = tk.StringVar(value="모의장치")
        ttk.Label(top, text="   장치").pack(side="left")
        modes = ttk.Combobox(top, textvariable=self.mode, values=["모의장치", "실물 myCobot"], state="readonly", width=14)
        modes.pack(side="left", padx=6)
        modes.bind("<<ComboboxSelected>>", self._mode_changed)
        self.host = tk.StringVar(value="192.0.2.25")
        ttk.Entry(top, textvariable=self.host, width=16).pack(side="left")
        ttk.Button(top, text="Pi 서버 시작", command=self._start_server).pack(side="left", padx=4)
        ttk.Button(top, text="장치 연결", command=self._connect).pack(side="left", padx=4)
        ttk.Button(top, text="현재 각도 조회", command=self._read).pack(side="left")
        ttk.Button(top, text="STOP · Esc", style="Stop.TButton", command=self._stop).pack(side="right")
        self.connection = tk.StringVar(value="연결 안 됨 · 시작 시 실제 장치 명령 없음")
        ttk.Label(shell, textvariable=self.connection, foreground="#38526d").pack(fill="x", pady=(5, 8))

        body = ttk.Panedwindow(shell, orient="horizontal")
        body.pack(fill="both", expand=True)
        left = ttk.Frame(body)
        right = ttk.Frame(body, width=850)
        body.add(left, weight=3)
        body.add(right, weight=2)
        cam_bar = ttk.Frame(left)
        cam_bar.pack(fill="x", pady=(0, 6))
        ttk.Button(cam_bar, text="데모 장면", command=self._demo).pack(side="left")
        self.camera_index = tk.StringVar(value="0")
        ttk.Entry(cam_bar, textvariable=self.camera_index, width=3).pack(side="left", padx=(8, 2))
        ttk.Button(cam_bar, text="카메라 열기", command=self._camera).pack(side="left")
        ttk.Button(cam_bar, text="영상 정지", command=self._camera_stop).pack(side="left", padx=3)
        self.method = tk.StringVar(value="특징점")
        methods = ttk.Combobox(cam_bar, textvariable=self.method, state="readonly", values=["특징점", "색상"], width=6)
        methods.pack(side="right")
        ttk.Button(cam_bar, text="대상 영역 등록", command=self._select).pack(side="right", padx=4)
        self.canvas = tk.Canvas(left, bg="#152537", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<ButtonPress-1>", self._mouse_down)
        self.canvas.bind("<B1-Motion>", self._mouse_drag)
        self.canvas.bind("<ButtonRelease-1>", self._mouse_up)
        self.pose_label = tk.StringVar(value="대상 영역을 드래그하여 등록하세요.")
        ttk.Label(left, textvariable=self.pose_label, wraplength=650, foreground="#164e65").pack(fill="x", pady=6)
        demo_bar = ttk.Frame(left)
        demo_bar.pack(fill="x")
        ttk.Button(demo_bar, text="데모 임의 이동", command=self._random_demo).pack(side="left")
        ttk.Button(demo_bar, text="데모 기준 위치", command=self._reset_demo).pack(side="left", padx=4)
        ttk.Button(demo_bar, text="가림 / 복구", command=self._hide_demo).pack(side="left")
        ttk.Label(left, text="데모: 물체 드래그 가능  |  카메라: 클릭 좌표 → 보정 탭에 등록\n색상 방식은 위치만 추적합니다. 회전 보정에는 특징점이 필요합니다.", foreground="#637287").pack(fill="x", pady=5)

        notebook = ttk.Notebook(right)
        notebook.pack(fill="both", expand=True, padx=(10, 0))
        trial = ttk.Frame(notebook, padding=10)
        teaching = ttk.Frame(notebook, padding=10)
        calibration = ttk.Frame(notebook, padding=10)
        notebook.add(trial, text="시험 실행")
        notebook.add(teaching, text="위치 · 조건")
        notebook.add(calibration, text="카메라 좌표 보정")
        self.notebook = notebook
        self.test_mode = tk.StringVar(value="fixed")
        ttk.Radiobutton(trial, text="① 정위치에서 쌓기", variable=self.test_mode, value="fixed", command=self._invalidate_plan).pack(anchor="w")
        ttk.Radiobutton(trial, text="② 이동한 대상 재인식 후 쌓기", variable=self.test_mode, value="moved", command=self._invalidate_plan).pack(anchor="w", pady=(3, 0))
        ttk.Radiobutton(trial, text="③ 이동한 병뚜껑 찾아 집기", variable=self.test_mode, value="pick", command=self._invalidate_plan).pack(anchor="w", pady=(3, 5))
        self.reference_label = tk.StringVar(value="기준 위치 미등록")
        ttk.Label(trial, textvariable=self.reference_label, wraplength=740).pack(fill="x")
        ttk.Button(trial, text="현재 인식 위치를 기준으로 저장", command=self._remember_reference).pack(fill="x", pady=6)
        self.layer_label = tk.StringVar(value="다음 층: 1")
        row = ttk.Frame(trial)
        row.pack(fill="x")
        ttk.Label(row, textvariable=self.layer_label).pack(side="left")
        ttk.Button(row, text="시험 초기화", command=self._reset_stack).pack(side="right")
        ttk.Button(trial, text="이동 계획 확인", command=self._preview).pack(fill="x", pady=7)
        self.plan_view = ttk.Treeview(trial, columns=("step", "value"), show="headings", height=3)
        self.plan_view.heading("step", text="순서")
        self.plan_view.heading("value", text="명령 / 목표")
        self.plan_view.column("step", width=135)
        self.plan_view.column("value", width=270)
        self.plan_view.pack(fill="both", expand=True)
        self.plan_view.bind("<Double-1>", self._plan_detail)
        self.arm_live = tk.BooleanVar(value=False)
        ttk.Checkbutton(trial, variable=self.arm_live, text="실물: 경로·집게·작업 공간 확인, 이번 실행 허용").pack(anchor="w", pady=(9, 3))
        ttk.Button(trial, text="선택 시험 · 한 번 실행", command=self._run).pack(fill="x", pady=4)
        ttk.Label(trial, text="③은 물체가 멈춘 뒤 집기→상승하고 집게를 유지합니다.\n동작 완료와 실제 파지·쌓기 성공은 별도로 확인하세요.", foreground="#637287", wraplength=740).pack(fill="x")
        result_row = ttk.Frame(trial)
        result_row.pack(fill="x", pady=5)
        ttk.Button(result_row, text="실제 결과: 성공", command=lambda: self._record_verdict("success")).pack(side="left", expand=True, fill="x")
        ttk.Button(result_row, text="실제 결과: 실패", command=lambda: self._record_verdict("failure")).pack(side="left", expand=True, fill="x", padx=(4, 0))

        ttk.Label(teaching, text="좌표: XYZ (mm), Rx·Ry·Rz (°) · 로봇 SDK 기준", foreground="#52667a").pack(anchor="w", pady=(0, 5))
        for key, label in [("pick", "집는 위치"), ("place", "첫 층 놓는 위치"), ("home", "대기 자세 J1~J6")]:
            ttk.Label(teaching, text=label).pack(anchor="w")
            row = ttk.Frame(teaching)
            row.pack(fill="x", pady=(2, 3))
            self.vars[key] = tk.StringVar()
            ttk.Entry(row, textvariable=self.vars[key]).pack(side="left", fill="x", expand=True)
            ttk.Button(row, text="현재값", command=lambda k=key: self._capture(k)).pack(side="left", padx=(4, 0))
        grid = ttk.Frame(teaching)
        grid.pack(fill="x")
        settings = [("layer_height", "한 층 높이 mm", "10"), ("layers", "계획 층수", "3"), ("lift_mm", "상승 여유 mm", "40"), ("speed", "속도 설정값", "25"), ("open_value", "집게 열림 0~100", "90"), ("close_value", "집게 닫힘 0~100", "20")]
        for i, (key, label, value) in enumerate(settings):
            ttk.Label(grid, text=label).grid(row=i//2, column=(i%2)*2, sticky="w", padx=(0, 4), pady=2)
            self.vars[key] = tk.StringVar(value=value)
            ttk.Entry(grid, textvariable=self.vars[key], width=7).grid(row=i//2, column=(i%2)*2+1, sticky="ew", padx=(0, 8))
        self.yaw_correction = tk.BooleanVar(value=True)
        ttk.Checkbutton(teaching, text="대상 회전만큼 놓는 위치·방향 보정", variable=self.yaw_correction).pack(anchor="w", pady=3)
        ttk.Label(teaching, text="작업 범위: X최소, X최대, Y최소, Y최대, Z최소, Z최대").pack(anchor="w")
        self.vars["workspace"] = tk.StringVar()
        ttk.Entry(teaching, textvariable=self.vars["workspace"]).pack(fill="x", pady=(3, 8))
        ttk.Label(teaching, text="고정 카메라·같은 높이의 추적면 기준. 장애물 검사는 별도입니다.", foreground="#637287", wraplength=740).pack(fill="x", pady=3)
        row = ttk.Frame(teaching)
        row.pack(fill="x", pady=6)
        ttk.Button(row, text="자세 유지 ON", command=lambda: self._robot_action("hold")).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="RELEASE", command=lambda: self._robot_action("release")).pack(side="left", fill="x", expand=True, padx=(5, 0))
        ttk.Button(row, text="집게 열기", command=self._open_gripper).pack(side="left", fill="x", expand=True, padx=(5, 0))
        row = ttk.Frame(teaching)
        row.pack(fill="x", pady=5)
        ttk.Button(row, text="설정 저장", command=self._save_profile).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="설정 불러오기", command=self._load_profile).pack(side="left", fill="x", expand=True, padx=(5, 0))

        ttk.Label(calibration, text="추적할 표면과 같은 높이에서 넓게 분포한 4점 이상을 등록합니다.\n영상 px → 로봇 XY(mm) 보정 후 별도 2점을 검증하세요.", wraplength=740).pack(fill="x")
        self.pixel_label = tk.StringVar(value="영상에서 기준점을 클릭하세요.")
        selection_row = ttk.Frame(calibration)
        selection_row.pack(fill="x", pady=6)
        ttk.Label(selection_row, textvariable=self.pixel_label, foreground="#17718a").pack(side="left")
        ttk.Button(selection_row, text="인식 중심 선택", command=self._select_detection_center).pack(side="right")
        fields = ttk.Frame(calibration)
        fields.pack(fill="x")
        self.cal_x, self.cal_y = tk.StringVar(), tk.StringVar()
        ttk.Label(fields, text="로봇 X").pack(side="left")
        ttk.Entry(fields, textvariable=self.cal_x, width=9).pack(side="left", padx=4)
        ttk.Label(fields, text="Y").pack(side="left")
        ttk.Entry(fields, textvariable=self.cal_y, width=9).pack(side="left", padx=4)
        ttk.Button(calibration, text="현재 선택점 + 입력 XY 등록", command=self._add_pair).pack(fill="x", pady=6)
        self.pair_view = ttk.Treeview(calibration, columns=("pixel", "robot"), show="headings", height=6)
        self.pair_view.heading("pixel", text="영상 px")
        self.pair_view.heading("robot", text="로봇 mm")
        self.pair_view.column("pixel", width=190)
        self.pair_view.column("robot", width=190)
        self.pair_view.pack(fill="x")
        row = ttk.Frame(calibration)
        row.pack(fill="x", pady=6)
        ttk.Button(row, text="선택점 삭제", command=self._remove_pair).pack(side="left")
        ttk.Button(row, text="보정 계산", command=self._fit).pack(side="right")
        self.cal_label = tk.StringVar(value="좌표 보정 필요")
        ttk.Label(calibration, textvariable=self.cal_label, wraplength=740).pack(fill="x", pady=8)
        ttk.Button(calibration, text="별도 검증점: 선택점과 입력 XY 비교", command=self._check_calibration).pack(fill="x")
        ttk.Label(calibration, text="별도 2점 모두 오차 ≤2 mm 필요. 실제 조립 공차는 따로 검증합니다.\n높이·해상도·카메라 위치가 바뀌면 다시 보정하세요.", foreground="#637287", wraplength=740).pack(fill="x", pady=6)

        bottom = ttk.Frame(shell)
        bottom.pack(side="bottom", before=body, fill="x", pady=(6, 0))
        self.status = tk.StringVar(value="모의 환경 준비 중")
        ttk.Label(bottom, textvariable=self.status, foreground="#164e65", font=("맑은 고딕", -24, "bold"), wraplength=1720).pack(anchor="w")
        self.log_box = tk.Text(bottom, height=3, state="disabled", font=("맑은 고딕", -20), bg="#eff3f8", relief="flat")
        self.log_box.pack(fill="x", pady=(4, 0))
        for value in self.vars.values():
            value.trace_add("write", lambda *_: self._invalidate_plan())
        self.yaw_correction.trace_add("write", lambda *_: self._invalidate_plan())
        self.manual = ManualPanel(self, notebook)
        self.xy_teach = XYTeachingPanel(self, notebook)

    def _log(self, message):
        line=f'{datetime.now().isoformat(timespec="milliseconds")}  {message}\n'
        try:
            with self.log_path.open('a',encoding='utf-8') as output: output.write(line)
        except OSError as exc:
            # Disk logging failure must not prevent STOP/UI event processing.
            self.log_error=str(exc)
        self.log_box.configure(state="normal")
        self.log_box.insert("end", f"{datetime.now():%H:%M:%S}  {message}\n")
        if int(self.log_box.index("end-1c").split(".")[0]) > 150:
            self.log_box.delete("1.0", "25.0")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _idle(self):
        if self.busy:
            raise RuntimeError("실행 중에는 설정을 바꿀 수 없습니다. 먼저 STOP을 누르세요.")
        if self.stop_pending.is_set():
            raise RuntimeError("STOP 전달 처리 중입니다. 응답 기록을 확인한 뒤 진행하세요.")

    def _try(self, action):
        try:
            return action()
        except Exception as exc:
            self._log(str(exc))
            messagebox.showerror("확인 필요", str(exc), parent=self.root)

    def _invalidate_plan(self):
        self.pending_plan = []
        self.pending_target = None
        self.pending_config = None
        self.arm_live.set(False)

    def _reset_tracking(self):
        with self.worker.lock:
            self.detector.clear()
            self.worker.calibration = None
        self.worker.invalidate()
        self.pairs, self.checks = [], []
        self.reference = None
        self.tool_teaching = None
        self.calibration_shape = None
        self.calibration_source = None
        self.selected_point = None
        self.selected_point_evidence = None
        self.pixel_label.set("영상에서 기준점을 클릭하세요.")
        self.reference_label.set("기준 위치 미등록")
        self.cal_label.set("좌표 보정 필요")
        for row in self.pair_view.get_children():
            self.pair_view.delete(row)
        self._invalidate_plan()

    def _demo(self):
        def action():
            self._idle()
            if self.mode.get() != "모의장치":
                raise ValueError("데모 장면은 모의장치에서만 사용할 수 있습니다.")
            self._reset_tracking()
            self.worker.start_demo()
            scene = self.worker.scene
            frame = scene.render()
            with self.worker.lock:
                self.detector.teach(frame, scene.roi, method="template")
                cal = Calibration()
                cal.fit([[0, 0], [800, 0], [800, 600], [0, 600]], [[100, -100], [260, -100], [260, 20], [100, 20]])
                self.worker.calibration = cal
            self.worker.invalidate()
            self.calibration_shape = (800, 600)
            self.calibration_source = "demo"
            self.reference = [180., -40., 0.]
            self.reference_kind = "pick" if self.test_mode.get()=="pick" else "stack"
            self.reference_label.set("데모 기준: X 180.00 / Y -40.00 / 방향 0.00°")
            self.cal_label.set("데모용 좌표 변환 · 실물에 사용할 수 없음")
            defaults = {"pick": [150, -70, 80, 180, 0, 0], "place": [180, -40, 80, 180, 0, 0], "home": [0, -20, 30, 0, 0, 0], "workspace": [100, 260, -100, 20, 40, 250]}
            for key, value in defaults.items():
                self.vars[key].set(six_text(value))
            self.method.set("특징점")
            self.yaw_correction.set(True)
            self.stack_index = 0
            self.needs_reconcile = False
            self.layer_label.set("다음 층: 1")
            self.status.set("모의장치 · 물체를 옮긴 뒤 두 시험을 비교하세요.")
            self._log("데모 장면과 가상 좌표를 준비했습니다. 실제 카메라·로봇에는 연결하지 않았습니다.")
        self._try(action)

    def _mode_changed(self, event=None):
        def action():
            if self.busy or self.stop_pending.is_set():
                self.mode.set(self.active_mode)
                self._idle()
            self._idle()
            self.manual.disarm(clear_range=True)
            if self.robot:
                self.robot.disconnect()
                self.robot = None
            self._reset_tracking()
            self.worker.stop()
            for key in ("pick", "place", "home", "workspace"):
                self.vars[key].set("")
            self.stack_index = 0
            self.needs_reconcile = False
            self.last_result = None
            self.active_mode = self.mode.get()
            self.layer_label.set("다음 층: 1")
            self.connection.set("연결 안 됨 · 설정을 다시 준비하세요.")
            self._log("장치 모드 변경: 기존 대상·좌표 보정·시험 허용을 초기화했습니다.")
            if self.mode.get() == "모의장치":
                self._demo()
        self._try(action)

    def _async(self, fn, done=None):
        self._idle()
        self.busy = True
        def job():
            try:
                value = fn()
                self.events.put(("done", done, value))
            except Exception as exc:
                self.events.put(("error", None, str(exc)))
        threading.Thread(target=job, daemon=True).start()

    def _connect(self):
        def action():
            self._idle()
            self.manual.disarm(clear_range=True)
            simulated = self.mode.get() == "모의장치"
            host = self.host.get().strip()
            self.connection.set(f"{'모의장치' if simulated else host+':9000'} 연결 중 · 이동 명령 없음")
            def job():
                if self.robot:
                    self.robot.disconnect()
                self.robot = None
                adapter = RobotAdapter(simulate=simulated, host=host, port=9000)
                state = adapter.connect()
                self.robot = adapter
                return state
            self._async(job, self._show_state)
        self._try(action)

    def _start_server(self):
        def action():
            self._idle()
            if self.mode.get() != '실물 myCobot':
                self.status.set('모의장치는 Pi 서버가 필요 없습니다. 장치 연결을 누르세요.')
                return
            host=self.host.get().strip()
            self.status.set('Pi 서버 확인·시작 중 · SSH · 팔 이동 없음')
            def done(result):
                label='이미 실행 중' if result['status']=='already_running' else '시작 완료'
                text=f"Pi 서버 {label} · PID {result['pid']} · 포트 {result['port']}"
                self.status.set(text+' · 장치 연결을 누르세요.')
                self._log(text+' · 이동·토크 명령 없음')
            self._async(lambda:start_pi_server(host),done)
        self._try(action)

    def _show_state(self, state, *, prepare=True):
        self.manual.show_state(state)
        self.connection.set(f"{'모의장치' if self.robot.simulate else '실물'} 연결 · J1~J6: {six_text(state['angles'])}")
        self._log(f"현재 각도: {six_text(state['angles'])} / 좌표: {six_text(state['coords'])}")
        if state.get('thermal_warning'):
            self.status.set(state['thermal_warning'])
            self._log(state['thermal_warning'])
            return
        if prepare and not self.manual.active and self.robot.fine_jog is None:
            self.manual.prepare()

    def _require_robot(self):
        if not self.robot:
            raise RuntimeError("먼저 장치를 연결하세요. 모의장치도 연결 버튼을 누르면 됩니다.")
        if not self.robot.connected:
            self.connection.set('연결 끊김 · 장치 연결 버튼으로 다시 연결하세요.')
            raise ConnectionError('로봇 연결이 종료됐습니다. 장치 연결 버튼으로 다시 연결하세요.')

    def _read(self):
        def action():
            self._idle()
            self._require_robot()
            def done(state):
                self._show_state(state)
                if not self.robot.released_by_app: self.manual.prepare()
            self._async(self.robot.read_state, done)
        self._try(action)

    def _capture(self, key):
        def action():
            self._require_robot()
            def done(state):
                self.vars[key].set(six_text(state["angles" if key == "home" else "coords"]))
                self._show_state(state)
                self._invalidate_plan()
                self._log(f"{key} 현재값을 기억했습니다. 놓는 위치는 화면의 기준 위치와 함께 등록하세요.")
            self._async(self.robot.capture_state, done)
        self._try(action)

    def _robot_action(self, name):
        def action():
            self._idle()
            self._require_robot()
            self.manual.disarm()
            if name == "release" and not messagebox.askokcancel("토크 해제", "팔을 받쳐 낙하하지 않게 한 뒤 RELEASE 합니다.", parent=self.root):
                return
            def job():
                self.robot.stop_fine_jog(wait=True)
                if name == "hold":
                    self.robot.reset_stop()
                return getattr(self.robot, name)()
            def done(result):
                self._log(f"{name} 요청 응답: {result} · 실제 상태는 팔에서 확인하세요.")
                if name=='release':
                    self.manual.disarm()
                    self.manual.ready_text.set('RELEASE 상태 · 자세 유지 ON 후 조작 가능')
                    self.status.set('RELEASE 요청 완료 · 수동 감시 중지 · 자세 유지 ON 전 이동 차단')
                else:
                    self.status.set('자세 유지 ON 응답 확인 · 미세조정 준비 중')
                    self.manual.prepare()
            self._async(job, done)
        self._try(action)

    def _camera(self):
        def action():
            self._idle()
            index = int(self.camera_index.get())
            if not 0 <= index <= 20:
                raise ValueError("카메라 번호는 0~20으로 입력하세요.")
            self._reset_tracking()
            self.worker.start_camera(index)
            self.status.set(f"카메라 {index} 연결 중 · 대상과 좌표를 등록하세요.")
        self._try(action)

    def _open_gripper(self):
        def action():
            self._idle()
            self._require_robot()
            value=int(self.vars['open_value'].get())
            speed=int(self.vars['speed'].get())
            if not 0<=value<=100 or not 1<=speed<=100:
                raise ValueError("집게 개도 0~100, 속도 1~100을 확인하세요.")
            if not self.robot.simulate and not messagebox.askokcancel("집게 열기", "잡고 있는 물체를 받치거나 내려놓은 상태에서 집게를 엽니다.", parent=self.root):
                return
            adapter=self.robot
            def job():
                adapter.reset_stop()
                return adapter.gripper(value,speed)
            self._async(job,lambda result:self._log(f"집게 열기 응답: {result}"))
        self._try(action)

    def _camera_stop(self):
        def action():
            self._idle()
            self.worker.stop()
            self._invalidate_plan()
            self.status.set("영상 정지 · 시험 실행 차단")
        self._try(action)

    def _select(self):
        def action():
            self._idle()
            if self.worker.snapshot().get("frame") is None:
                raise ValueError("먼저 영상을 여세요.")
            self.selecting = True
            self.status.set("추적할 부분을 사각형으로 드래그하세요. 쌓을 때 가려지지 않는 부분을 선택하세요.")
        self._try(action)

    def _image_point(self, event):
        scale, ox, oy = self.render_transform
        frame = self.last_snapshot.get("frame")
        if frame is None:
            return None
        x, y = (event.x - ox)/scale, (event.y - oy)/scale
        h, w = frame.shape[:2]
        return (max(0, min(w-1, x)), max(0, min(h-1, y)))

    def _mouse_down(self, event):
        if self.busy and self.selecting:
            return
        point = self._image_point(event)
        if point:
            self.drag_start = point
            self.selected_point = point
            self.selected_point_evidence = {"selection": "manual_click"}
            self.pixel_label.set(f"선택 영상 좌표: {point[0]:.1f}, {point[1]:.1f} px")

    def _select_detection_center(self):
        def action():
            self._idle()
            if self.selecting:
                raise ValueError("대상 영역 등록을 마친 뒤 인식 중심을 선택하세요.")
            evidence = self.worker.stable_detection_center()
            point = tuple(evidence['center_px'])
            self.selected_point = point
            self.selected_point_evidence = evidence
            self.pixel_label.set(f"인식 중심: {point[0]:.2f}, {point[1]:.2f} px")
            self._log("인식 중심 선택: " + json.dumps(evidence, ensure_ascii=False, allow_nan=False))
        self._try(action)

    def _mouse_drag(self, event):
        point = self._image_point(event)
        if not point or not self.drag_start:
            return
        if self.selecting:
            self.canvas.delete("selection")
            scale, ox, oy = self.render_transform
            self.canvas.create_rectangle(self.drag_start[0]*scale+ox, self.drag_start[1]*scale+oy, point[0]*scale+ox, point[1]*scale+oy, outline="#ffc857", width=2, tags="selection")
        elif self.last_snapshot.get("source") == "demo":
            self.worker.scene.set_pose(point[0], point[1], self.worker.scene.pose[2])

    def _mouse_up(self, event):
        point = self._image_point(event)
        if self.selecting and point and self.drag_start:
            def action():
                self._idle()
                x1, y1 = self.drag_start
                x2, y2 = point
                roi = (int(min(x1, x2)), int(min(y1, y2)), int(abs(x2-x1)), int(abs(y2-y1)))
                if min(roi[2:]) < 40:
                    raise ValueError("대상 영역은 최소 40×40 px 이상 선택하세요.")
                method = "template" if self.method.get() == "특징점" else "color"
                with self.worker.lock:
                    self.detector.teach(self.last_snapshot["frame"], roi, method=method)
                self.worker.invalidate()
                self.reference = None
                self.checks = []
                self.cal_label.set("대상 표면 변경됨 · 같은 높이인지 확인하고 별도 검증을 다시 하세요.")
                self.reference_label.set("대상 변경됨 · 기준 위치를 다시 등록하세요.")
                self.yaw_correction.set(method == "template")
                self._invalidate_plan()
                self._log(self.detector.describe())
            self._try(action)
        self.selecting = False
        self.drag_start = None
        self.canvas.delete("selection")

    def _random_demo(self):
        if self.last_snapshot.get("source") == "demo":
            rng = np.random.default_rng()
            self.worker.scene.set_pose(float(rng.uniform(250, 550)), float(rng.uniform(200, 400)), float(rng.uniform(-25, 25)))

    def _reset_demo(self):
        if self.last_snapshot.get("source") == "demo":
            self.worker.scene.set_pose(400, 300, 0)
            self.worker.scene.hide = False

    def _hide_demo(self):
        if self.last_snapshot.get("source") == "demo":
            self.worker.scene.hide = not self.worker.scene.hide

    def _remember_reference(self):
        def action():
            self._idle()
            self.reference = list(self.worker.monitor.stable_pose())
            self.reference_kind = "pick" if self.test_mode.get()=="pick" else "stack"
            self.reference_label.set(f"기준: X {self.reference[0]:.2f} / Y {self.reference[1]:.2f} / 방향 {self.reference[2]:.2f}°")
            self._invalidate_plan()
            self._log("집는 자세와 대응하는 병뚜껑 기준을 저장했습니다." if self.reference_kind=="pick" else "현재 인식 기준을 저장했습니다. 첫 층 놓는 좌표가 이 기준에 대응하는지 확인하세요.")
        self._try(action)

    def _add_pair(self):
        def action():
            self._idle()
            if self.selected_point is None:
                raise ValueError("영상에서 기준점을 먼저 클릭하세요.")
            robot = [float(self.cal_x.get()), float(self.cal_y.get())]
            if not all(math.isfinite(x) for x in robot):
                raise ValueError("유효한 숫자를 입력하세요.")
            self.pairs.append([list(self.selected_point), robot])
            self.pair_view.insert("", "end", values=(six_text(self.selected_point), six_text(robot)))
            self._log("보정점 등록: " + json.dumps({"pixel": list(self.selected_point), "robot": robot,
                      "selection_evidence": self.selected_point_evidence}, ensure_ascii=False, allow_nan=False))
            self._clear_calibration()
        self._try(action)

    def _clear_calibration(self):
        with self.worker.lock:
            self.worker.calibration = None
        self.worker.invalidate()
        self.checks = []
        self.reference = None
        self.reference_label.set("좌표 보정 변경됨 · 기준 위치를 다시 등록하세요.")
        self.cal_label.set("보정점을 수정했습니다. 다시 계산하세요.")
        self._invalidate_plan()

    def _remove_pair(self):
        def action():
            self._idle()
            selected = self.pair_view.selection()
            if selected:
                indexes = sorted((self.pair_view.index(x) for x in selected), reverse=True)
                for i in indexes:
                    del self.pairs[i]
                for row in selected:
                    self.pair_view.delete(row)
                self._clear_calibration()
        self._try(action)

    def _fit(self):
        def action():
            self._idle()
            cal = Calibration()
            cal.fit([x[0] for x in self.pairs], [x[1] for x in self.pairs])
            snap = self.worker.snapshot()
            if snap.get("frame") is None:
                raise ValueError("카메라 영상이 없습니다.")
            with self.worker.lock:
                self.worker.calibration = cal
            self.worker.invalidate()
            self.checks = []
            self.reference = None
            self.calibration_shape = tuple(snap["shape"])
            self.calibration_source = snap["source"]
            self.cal_label.set("보정 계산 완료 · 별도 검증점 0/2 · 기준 위치 재등록 필요")
            self._invalidate_plan()
        self._try(action)

    def _check_calibration(self):
        def action():
            self._idle()
            cal = self.worker.calibration
            if cal is None or self.selected_point is None:
                raise ValueError("보정 계산 후 별도 점을 클릭하세요.")
            actual = np.array([float(self.cal_x.get()), float(self.cal_y.get())])
            if not np.isfinite(actual).all() or not cal.contains(self.selected_point):
                raise ValueError("보정 범위 안의 점과 유효한 XY를 입력하세요.")
            prior = [p[0] for p in self.pairs] + [p["pixel"] for p in self.checks]
            if any(np.linalg.norm(np.array(p)-self.selected_point) < 20 for p in prior):
                raise ValueError("계산점·이전 검증점에서 20 px 이상 떨어진 새로운 점을 선택하세요.")
            predicted = cal.map_point(self.selected_point)
            error = float(np.linalg.norm(actual-predicted))
            check = {"pixel": list(self.selected_point), "actual": actual.tolist(), "predicted": list(predicted),
                     "error_mm": error, "selection_evidence": self.selected_point_evidence}
            self.checks.append(check)
            good = sum(c["error_mm"] <= 2 for c in self.checks)
            self.cal_label.set(f"검증 {len(self.checks)}점 · 최신 오차 {error:.2f} mm · 2 mm 이내 {good}점")
            self._log(f"별도 보정 검증 오차: {error:.2f} mm")
            self._log("보정 검증 상세: " + json.dumps(check, ensure_ascii=False, allow_nan=False))
        self._try(action)

    def _recipe(self):
        if self.reference is None:
            raise ValueError("현재 인식 위치를 기준으로 저장하세요.")
        values = {"reference": list(self.reference), "yaw_correction": self.yaw_correction.get()}
        picking=self.test_mode.get()=="pick"
        for key in (("pick", "workspace") if picking else ("pick", "place", "home", "workspace")):
            values[key] = [float(x.strip()) for x in self.vars[key].get().split(",")]
        if picking:
            # Unused StackRecipe fields remain valid without requiring users to
            # teach a destination/home for this source-only experiment.
            values['place']=values['pick'][:]
            values['home']=[0.]*6
        for key in (("lift_mm",) if picking else ("layer_height", "lift_mm")):
            values[key] = float(self.vars[key].get())
        for key in (("speed", "open_value", "close_value") if picking else ("layers", "speed", "open_value", "close_value")):
            values[key] = int(self.vars[key].get())
        if picking:
            values['layers']=1
            values['layer_height']=1.
        snap = self.worker.snapshot()
        if snap.get("detection") and snap["detection"].method == "color" and values["yaw_correction"]:
            raise ValueError("색상 방식은 방향을 구분하지 못합니다. 회전 보정을 끄세요.")
        if self.tool_teaching:
            reference = self.tool_teaching["reference_flange_coords"]
            if (not picking or values["yaw_correction"] or len(values["pick"]) != 6
                    or any(abs(angle_delta(a, b)) > .05 for a, b in zip(values["pick"][3:], reference[3:]))):
                raise ValueError("집게 길이로 보정한 기준 방향이 바뀌었습니다. 집기 방향을 복원하거나 다시 보정하세요.")
        return StackRecipe.from_dict(values)

    def _make_plan(self):
        recipe = self._recipe()
        picking=self.test_mode.get()=="pick"
        if self.reference_kind != ("pick" if picking else "stack"):
            raise ValueError("집기/쌓기 대상의 역할이 바뀌었습니다. 해당 자세에서 현재 인식 위치를 기준으로 다시 저장하세요.")
        current = self.worker.monitor.stable_pose()
        snap = self.worker.snapshot()
        if tuple(snap.get("shape", ())) != tuple(self.calibration_shape or ()) or snap.get("source") != self.calibration_source:
            raise ValueError("영상 입력이나 해상도가 바뀌었습니다. 다시 좌표 보정하세요.")
        if not picking and self.stack_index >= recipe.layers:
            raise ValueError("계획한 층까지 끝났습니다. 결과 기록 후 층수를 초기화하세요.")
        if self.test_mode.get() == "fixed":
            if math.dist(current[:2], self.reference[:2]) > 3 or abs(angle_delta(current[2], self.reference[2])) > 5:
                raise ValueError("정위치 시험: 대상이 기준 위치에서 벗어났습니다. 복구하거나 ② 이동 시험을 선택하세요.")
            target = tuple(self.reference)
        else:
            target = tuple(current)
        steps = plan_pick(recipe,target) if picking else [s for s in plan_stack(recipe, target) if s.layer == self.stack_index]
        if not steps:
            raise ValueError("실행할 단계가 없습니다.")
        return recipe, target, steps

    def _preview(self):
        def action():
            self._idle()
            recipe, target, steps = self._make_plan()
            self.pending_plan, self.pending_target = steps, target
            self.pending_config = self._plan_signature(recipe)
            for row in self.plan_view.get_children():
                self.plan_view.delete(row)
            for i, step in enumerate(steps):
                value = six_text(step.value) if isinstance(step.value, (list, tuple)) else str(step.value)
                self.plan_view.insert("", "end", values=(f"{i+1}. {step.label}", value))
            picking=self.test_mode.get()=="pick"
            actual = corrected_pick(recipe,target) if picking else corrected_place(recipe, target, self.stack_index)
            self.status.set(f"{'집기' if picking else str(self.stack_index+1)+'층 놓기'} 계획 · XYZ {six_text(actual[:3])} mm · 실물 실행 전 경로 확인")
        self._try(action)

    def _plan_signature(self, recipe):
        return json.dumps({"recipe": recipe.to_dict(), "layer": self.stack_index,
                           "test": self.test_mode.get(), "source": self.calibration_source,
                           "shape": self.calibration_shape}, sort_keys=True, allow_nan=False)

    def _plan_detail(self, event=None):
        selected = self.plan_view.selection()
        if not selected:
            return
        index = self.plan_view.index(selected[0])
        if index >= len(self.pending_plan):
            return
        step = self.pending_plan[index]
        value = six_text(step.value) if isinstance(step.value, (list, tuple)) else str(step.value)
        messagebox.showinfo("선택 단계 전체 값", f"{step.label}\n{step.kind}\n{value}\n속도 설정값: {step.speed}\n작업 범위: {six_text(step.workspace)}", parent=self.root)

    def _run(self):
        def action():
            self._idle()
            self._require_robot()
            recipe, target, steps = self._make_plan()
            simulated = self.robot.simulate
            snap = self.worker.snapshot()
            if not simulated:
                if self.needs_reconcile:
                    raise ValueError("이전 실제 결과를 기록하거나 층수 초기화에서 현재 층수를 확인하세요.")
                if not snap.get("source", "").startswith("camera:"):
                    raise ValueError("실물 로봇에는 실제 카메라 입력이 필요합니다.")
                if len(self.checks) < 2 or any(c["error_mm"] > 2 for c in self.checks):
                    raise ValueError("실물 실행 전 별도 2점 이상에서 보정 오차가 모두 2 mm 이내여야 합니다.")
                if not self.pending_plan or self.pending_target is None:
                    raise ValueError("먼저 이동 계획 확인을 눌러 경로를 확인하세요.")
                if self.pending_config != self._plan_signature(recipe):
                    raise ValueError("계획 확인 후 시험 조건이 바뀌었습니다. 계획을 다시 확인하세요.")
                if math.dist(target[:2], self.pending_target[:2]) > 1 or abs(angle_delta(target[2], self.pending_target[2])) > 2:
                    raise ValueError("계획 확인 후 대상이 움직였습니다. 계획을 다시 확인하세요.")
                if not self.arm_live.get():
                    raise ValueError("실물 경로와 작업 공간을 확인하고 이번 실행 허용을 선택하세요.")
            self.arm_live.set(False)
            self.robot.reset_stop()
            adapter = self.robot
            expected_source, expected_shape = snap["source"], tuple(snap["shape"])
            index = self.stack_index
            mode = self.test_mode.get()
            picking=mode=="pick"
            tool_offset=tuple(self.tool_teaching["offset_local_mm"]) if self.tool_teaching else (0.,0.,0.)
            pick_guard=PickGuard(self.worker,target,expected_source,expected_shape) if picking else None
            record = {"started_at": datetime.now().isoformat(), "simulated": simulated, "test": mode, "layer": index+1, "target": list(target), "reference": list(self.reference), "recipe": recipe.to_dict(), "program_completed": False, "physical_result": "not_applicable" if simulated else "unconfirmed", "events": []}
            started = time.monotonic()
            def guard():
                if pick_guard:
                    pick_guard()
                    return
                current = self.worker.snapshot()
                if current["source"] != expected_source or tuple(current["shape"]) != expected_shape:
                    raise RuntimeError("시험 중 영상 입력 또는 해상도가 바뀌었습니다.")
                self.worker.monitor.guard(target, max_shift=3, max_yaw=5)
            def on_step(i, step):
                if pick_guard and step.phase=='grasp_commit':
                    pick_guard.begin_close()
                    record['source_tracking_finished_at_close']=True
                    self.events.put(("log",None,"집기 직전 위치 확인 완료 · 이후 상승은 같은 평면의 병뚜껑 위치를 추적하지 않습니다. 실제 파지는 별도 확인하세요."))
                entry = {"elapsed_s": round(time.monotonic()-started, 3), "step": i+1, "label": step.label, "kind": step.kind, "target": step.value}
                record["events"].append(entry)
                self.events.put(("step", None, f"{'집기' if picking else str(index+1)+'층'} · {i+1}/{len(steps)} {step.label}"))
            def job():
                try:
                    run_plan(adapter, steps, guard=guard, on_step=on_step, tool_offset=tool_offset)
                    record["program_completed"] = True
                except Exception as exc:
                    record["error"] = str(exc)
                    record["stop_response"] = adapter.last_stop
                record["finished_at"] = datetime.now().isoformat()
                record["duration_s"] = round(time.monotonic()-started, 3)
                record["id"] = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
                destination = self.data_dir / ("simulation" if simulated else "real") / "results" / (record["id"]+".json")
                save_json(destination, record)
                return record, destination
            self._async(job, self._trial_done)
            self.status.set("집기 시작 · 닫기 전 이동/인식 손실 시 중단 · 상승 후 집게 유지" if picking else "시험 시작 · 대상 이동/인식 손실 시 중단 · STOP은 토크를 해제하지 않음")
        self._try(action)

    def _trial_done(self, value):
        record, path = value
        self.last_result = (record, path)
        self.pending_plan = []
        self.pending_config = None
        if record["program_completed"]:
            if record["simulated"] and record.get('test')!='pick':
                self.stack_index += 1
                self.layer_label.set(f"다음 층: {self.stack_index+1}")
            self.status.set("동작 순서 완료 · 실제 쌓기 성공 여부를 확인 후 기록하세요." if not record["simulated"] else "모의 동작 순서 완료 · 물리적 쌓기 검증은 수행하지 않음")
            if record.get('test')=='pick':
                self.status.set("집기·상승 순서 완료 · 집게 유지 중 · 실제 병뚜껑 파지 여부는 직접 확인하세요." if not record['simulated'] else "모의 집기·상승 완료 · 실제 파지 검증은 수행하지 않음")
        else:
            self.status.set("시험 중단 · 팔 상태 확인 필요 · 자동 재시도 없음")
            self._log(record.get("error", "시험 실패"))
        if not record["simulated"]:
            self.needs_reconcile = True
            self.layer_label.set("실제 파지 결과 확인 필요" if record.get('test')=='pick' else f"{self.stack_index+1}층 실제 결과 확인 필요")
        self._log(f"결과 저장: {path}")

    def _record_verdict(self, verdict):
        def action():
            self._idle()
            if not self.last_result or self.last_result[0]["simulated"]:
                raise ValueError("실물 시험 결과가 있어야 실제 성공/실패를 기록할 수 있습니다.")
            record, path = self.last_result
            note = simpledialog.askstring("실제 쌓기 결과", "관찰 내용 또는 오차(mm)를 기록하세요. (선택)", parent=self.root)
            if note is None:
                return
            record["physical_result"] = verdict
            record["observation"] = note
            record["reviewed_at"] = datetime.now().isoformat()
            save_json(path, record)
            if record.get('test')=='pick':
                self.needs_reconcile=True
                self.status.set("파지 결과 기록 완료 · 물체와 팔을 복구하고 층수 초기화로 다음 시험을 준비하세요.")
            elif verdict == "success" and record["program_completed"] and self.needs_reconcile:
                self.stack_index = int(record["layer"])
                self.needs_reconcile = False
                self.layer_label.set(f"다음 층: {self.stack_index+1}")
            elif verdict == "failure" or not record["program_completed"]:
                self.needs_reconcile = True
                self.status.set("실제 팔·적층물 상태를 확인한 뒤 층수 초기화에서 현재 층수를 입력하세요.")
            self._log(f"실제 결과 {verdict} 기록 완료")
        self._try(action)

    def _reset_stack(self):
        def action():
            self._idle()
            count = 0
            if self.mode.get() != "모의장치":
                if self.test_mode.get()=='pick':
                    if not messagebox.askokcancel("집기 시험 초기화", "병뚜껑을 내려놓고 팔·집게를 대기 상태로 복구했나요?\n이 버튼은 실제 팔을 움직이지 않고 시험 상태만 초기화합니다.", parent=self.root):
                        return
                else:
                    count = simpledialog.askinteger("실물 상태 확인", "팔과 집게를 안전한 대기 상태로 복구한 뒤,\n현재 정상적으로 쌓여 있는 층수를 입력하세요. (처음부터: 0)", minvalue=0, maxvalue=20, initialvalue=0, parent=self.root)
                if count is None:
                    return
            self.stack_index = count
            self.needs_reconcile = False
            self.layer_label.set(f"다음 층: {count+1}")
            self._invalidate_plan()
            self._log(f"현재 쌓인 층수 {count}개로 맞췄습니다. 팔과 부품도 해당 조건으로 준비하세요.")
        self._try(action)

    def _stop(self, *, preserve_manual=False):
        self.xy_teach.cancel.set()
        if not preserve_manual:
            self.manual.disarm()
        self.arm_live.set(False)
        self.status.set("STOP 요청 · 통신 실패 시 전달을 보장할 수 없음 · RELEASE 하지 않음")
        if self.robot:
            if self.stop_pending.is_set():
                return
            adapter = self.robot
            adapter.cancel.set()
            self.stop_pending.set()
            def job():
                try:
                    result = adapter.stop(manual=adapter.fine_jog is not None)
                    self.events.put(("log", None, f"STOP 응답: {result}"))
                except Exception as exc:
                    self.events.put(("log", None, f"STOP 전달 실패: {exc}"))
                finally:
                    self.stop_pending.clear()
            threading.Thread(target=job, daemon=True).start()

    def _save_profile(self):
        def action():
            self._idle()
            recipe = self._recipe()
            if self.worker.calibration is None or not self.detector.is_taught:
                raise ValueError("대상과 좌표 보정을 먼저 등록하세요.")
            path = filedialog.asksaveasfilename(parent=self.root, title="시험 설정 저장", initialdir=str(self.data_dir), defaultextension=".json", filetypes=[("설정 JSON", "*.json")])
            if not path:
                return
            path = Path(path)
            with self.worker.lock:
                self.detector.save(path.with_suffix(".npz"))
                cal = self.worker.calibration.to_dict()
            config = {"schema": 1, "simulated": self.mode.get() == "모의장치", "recipe": recipe.to_dict(), "calibration": cal, "shape": self.calibration_shape, "source": self.calibration_source, "pairs": self.pairs, "checks": self.checks, "detector_file": path.with_suffix(".npz").name, "test_mode":self.test_mode.get(), "reference_kind":self.reference_kind}
            config["tool_teaching"] = self.tool_teaching
            save_json(path, config)
            self._log(f"설정과 대상 이미지 저장: {path}")
        self._try(action)

    def _load_profile(self):
        def action():
            self._idle()
            path = filedialog.askopenfilename(parent=self.root, title="시험 설정 불러오기", filetypes=[("설정 JSON", "*.json")])
            if not path:
                return
            path = Path(path)
            data = json.loads(path.read_text(encoding="utf-8"))
            if data.get("schema") == TEACHING_SCHEMA:
                self._restore_teaching_record(data)
                return
            if data.get("schema") != 1 or data.get("simulated") != (self.mode.get() == "모의장치"):
                raise ValueError("설정 버전 또는 모의/실물 구분이 현재 모드와 다릅니다.")
            binding = geometry_binding(data.get("tool_teaching"))
            recipe = StackRecipe.from_dict(data["recipe"])
            cal = Calibration.from_dict(data["calibration"])
            name = data["detector_file"]
            if Path(name).name != name:
                raise ValueError("설정과 같은 폴더의 대상 파일만 읽을 수 있습니다.")
            replacement = Detector()
            replacement.load(path.parent/name)
            with self.worker.lock:
                self.detector = replacement
                self.worker.detector = replacement
                self.worker.calibration = cal
            self.worker.invalidate()
            self.tool_teaching = binding
            for key, value in recipe.to_dict().items():
                if key in self.vars:
                    self.vars[key].set(six_text(value) if isinstance(value, (list, tuple)) else str(value))
            if data.get('motion_setup_required'):
                # A session snapshot can preserve detector/failed checks while
                # the actual travel envelope is still untaught.
                self.vars['workspace'].set('')
            self.reference = list(recipe.reference)
            test_mode=data.get('test_mode','fixed')
            reference_kind=data.get('reference_kind','stack')
            if test_mode not in ('fixed','moved','pick') or reference_kind not in ('stack','pick'):
                raise ValueError("설정의 시험 종류가 올바르지 않습니다.")
            self.test_mode.set(test_mode)
            self.reference_kind=reference_kind
            self.reference_label.set(f"불러온 기준: {six_text(self.reference)}")
            self.yaw_correction.set(recipe.yaw_correction)
            self.method.set("색상" if replacement.method == "color" else "특징점")
            self.calibration_shape = tuple(data["shape"])
            self.calibration_source = data["source"]
            self.pairs = data.get("pairs", [])
            # Checks are deliberately not trusted after camera restart/repositioning.
            self.checks = []
            for row in self.pair_view.get_children():
                self.pair_view.delete(row)
            for pixel, robot in self.pairs:
                self.pair_view.insert("", "end", values=(six_text(pixel), six_text(robot)))
            self.cal_label.set("설정 로드 · 카메라 위치 확인 후 별도 2점 검증을 다시 하세요.")
            self.stack_index = 0
            self.needs_reconcile = self.mode.get() != "모의장치"
            self.layer_label.set("현재 실제 층수를 확인하세요." if self.needs_reconcile else "다음 층: 1")
            self._invalidate_plan()
            self._log("설정 로드 완료 · 자동 연결·이동 없음")
        self._try(action)

    def _restore_teaching_record(self, data):
        """Restore observations only; never arm, connect, move, or trust checks."""
        self._idle()
        if self.mode.get() != "실물 myCobot":
            raise ValueError("실물 교시 기록은 실물 모드에서만 불러올 수 있습니다.")
        record = parse_record(data)  # Validate completely before replacing state.
        self._reset_tracking()
        self.tool_teaching = record["binding"]
        self.pairs = record["pairs"]
        for pixel, xy in self.pairs:
            self.pair_view.insert("", "end", values=(six_text(pixel), six_text(xy)))
        self.vars["pick"].set(six_text(self.tool_teaching["reference_flange_coords"]))
        for key in ("open_value", "close_value"):
            self.vars[key].set(str(record[key]))
        self.camera_index.set(str(record["camera_index"]))
        self.method.set("색상")
        self.yaw_correction.set(False)
        self.test_mode.set("pick")
        self.reference_kind = "pick"
        self.stack_index = 0
        self.needs_reconcile = True
        self.cal_label.set(f"교시점 {len(self.pairs)}개 복원 · 보정 계산·별도 2점 검증 필요")
        self._log(f"미완료 교시점 {len(self.pairs)}개 복원 · 대상 재등록 필요 · 자동 연결·이동 없음")

    def _tick(self):
        if self.closed:
            return
        self.manual.heartbeat=time.monotonic()
        self.manual.refresh()
        try:
            while True:
                kind, done, value = self.events.get_nowait()
                if kind in ("done", "error"):
                    self.busy = False
                    self.xy_teach.finish()
                if kind == "done" and done:
                    try:
                        done(value)
                    except Exception as exc:
                        self.manual.disarm()
                        self.manual.finish()
                        self.status.set("결과 처리 실패 · 기록 확인")
                        self._log(str(exc))
                    if self.closed:
                        return
                elif kind == "error":
                    if self.robot and self.robot.fine_jog:
                        state,_=self.robot.fine_jog.snapshot()
                        self.manual.show_state(state)
                    self.manual.disarm()
                    self.manual.finish()
                    self.status.set("작업 실패 · 기록 확인")
                    if self.robot is None:
                        self.connection.set("장치 연결 안 됨 · 아래 오류 기록 확인")
                    elif not self.robot.connected:
                        self.connection.set('연결 끊김 · 장치 연결 버튼으로 다시 연결하세요. 표시 각도는 마지막 조회값입니다.')
                    self._log(value)
                elif kind == "step":
                    self.status.set(value)
                    self._log(value)
                elif kind == "log":
                    self._log(value)
                elif kind == "xy_state":
                    self._show_state(value,prepare=False)
        except queue.Empty:
            pass
        snap = self.worker.snapshot()
        self.last_snapshot = snap
        self._draw(snap)
        self.tick_id = self.root.after(60, self._tick)

    def _draw(self, snap):
        frame = snap.get("frame")
        if frame is None:
            self.pose_label.set(snap.get("error") or "영상 없음")
            if self.image_handle is not None:
                self.canvas.delete(self.image_handle)
                self.image_handle = None
            return
        display = frame.copy()
        detection = snap.get("detection")
        if detection:
            cv2.polylines(display, [np.int32(detection.corners)], True, (70, 220, 150), 2)
            center = tuple(int(x) for x in detection.center_px)
            cv2.drawMarker(display, center, (40, 235, 245), cv2.MARKER_CROSS, 20, 2)
        pose = snap.get("pose")
        if pose:
            try:
                self.worker.monitor.stable_pose()
                state = "안정"
            except Exception:
                state = "안정 대기"
            self.pose_label.set(f"{state} · X {pose[0]:.2f} / Y {pose[1]:.2f} mm / 방향 {pose[2]:.2f}° · 점수 {detection.score:.2f}")
        else:
            self.pose_label.set(snap.get("error") or ("대상 검출 · 좌표 보정 필요" if detection else "대상 미인식 · 시험 동작 차단"))
        h, w = display.shape[:2]
        cw, ch = max(1, self.canvas.winfo_width()), max(1, self.canvas.winfo_height())
        scale = min(cw/w, ch/h)
        dw, dh = max(1, int(w*scale)), max(1, int(h*scale))
        ox, oy = (cw-dw)/2, (ch-dh)/2
        self.render_transform = (scale, ox, oy)
        image = Image.fromarray(cv2.cvtColor(display, cv2.COLOR_BGR2RGB)).resize((dw, dh))
        self.photo = ImageTk.PhotoImage(image=image, master=self.root)
        if self.image_handle is None:
            self.image_handle = self.canvas.create_image(ox, oy, image=self.photo, anchor="nw")
        else:
            self.canvas.itemconfigure(self.image_handle, image=self.photo)
            self.canvas.coords(self.image_handle, ox, oy)
        self.canvas.tag_lower(self.image_handle)
        # Make selected pixels and recorded calibration locations visible so
        # the operator can place a target without ambiguous verbal directions.
        self.canvas.delete('calibration_overlay')
        if self.notebook.tab(self.notebook.select(), 'text') == '카메라 좌표 보정':
            for number, (pixel, _) in enumerate(self.pairs, 1):
                x, y = pixel[0]*scale+ox, pixel[1]*scale+oy
                self.canvas.create_oval(x-7, y-7, x+7, y+7, outline='#00bfff', width=3, tags='calibration_overlay')
                self.canvas.create_text(x+15, y-14, text=str(number), fill='#00bfff', font=('맑은 고딕', -24, 'bold'), tags='calibration_overlay')
            if self.selected_point is not None:
                x, y = self.selected_point[0]*scale+ox, self.selected_point[1]*scale+oy
                self.canvas.create_oval(x-10, y-10, x+10, y+10, outline='#ff42a1', width=3, tags='calibration_overlay')
                self.canvas.create_line(x-16, y, x+16, y, fill='#ff42a1', width=3, tags='calibration_overlay')
                self.canvas.create_line(x, y-16, x, y+16, fill='#ff42a1', width=3, tags='calibration_overlay')
                self.canvas.create_text(x+20, y-22, anchor='w', text='선택', fill='#ff42a1', font=('맑은 고딕', -20, 'bold'), tags='calibration_overlay')

    def _close(self):
        if self.busy:
            self._stop()
            self.status.set("정지 처리 중입니다. 완료 후 창을 닫아주세요.")
            return
        if self.stop_pending.is_set():
            self.status.set("STOP 전달 응답을 기다리는 중입니다. 처리 후 닫아주세요.")
            return
        if self.robot:
            adapter = self.robot
            adapter.cancel.set()
            def cleanup():
                response = adapter.stop(manual=adapter.fine_jog is not None)
                adapter.disconnect()
                return response
            def finished(response):
                self._log(f"종료 전 STOP 응답: {response}")
                self._destroy()
            self.status.set("종료 전 STOP 전달과 연결 해제를 처리하고 있습니다.")
            self._async(cleanup, finished)
            return
        self._destroy()

    def _destroy(self):
        self.closed = True
        try:
            self.root.after_cancel(self.tick_id)
        except tk.TclError:
            pass
        self.worker.stop()
        self.root.destroy()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, default=DATA)
    parser.add_argument("--manual", action="store_true", help="관절 미세조정 탭으로 시작; 자동 연결 없음")
    parser.add_argument("--smooth-comparison", action="store_true", help="전체 관절 저속 누름 화면으로 시작; 자동 연결/이동 없음")
    parser.add_argument("--j1-speed-comparison", action="store_true", help="J1 속도 2 · 최대 5도 비교 준비; 자동 연결/이동 없음")
    parser.add_argument("--j1-profile", action="store_true", help="J1 개선 모드 10도 화면 준비; 연결/모드 활성화/이동은 사용자가 실행")
    args = parser.parse_args()
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    root = tk.Tk()
    app=App(root, args.data_dir)
    if args.manual or args.smooth_comparison or args.j1_speed_comparison or args.j1_profile:
        root.title("비전 쌓기 시험 v5.19 · myCobot 280 · 관절 미세조정")
        app.notebook.select(app.manual.frame)
    if args.smooth_comparison:
        app.manual.smooth_trial.set(True)
    if args.j1_speed_comparison:
        app.manual.single.set(False)
        app.manual.smooth_range.set('5')
        app.manual.step.set('5')
        app.manual.j1_speed.set('2')
    if args.j1_profile:
        app.manual.single.set(False)
        app.manual.smooth_range.set('10')
        app.manual.step.set('10')
        app.manual.j1_speed.set('2')
    root.state('zoomed')
    root.mainloop()


if __name__ == "__main__":
    main()
