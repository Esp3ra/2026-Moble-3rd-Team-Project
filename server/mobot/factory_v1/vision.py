"""Four PC-owned cameras; hardware inference/calibration requires approved plugins."""
from concurrent.futures import ThreadPoolExecutor
import importlib
import threading
import cv2
import numpy as np
from .common import *
from .qr_roi import QrRoi

INSPECTION_PENDING=object()
INSPECTION_FRAMES=3
INSPECTION_PREVIEW_SECONDS=5.0
SERVER_ROOT=Path(__file__).resolve().parents[1]


class PcVision:
    def __init__(self,app,simulation=False):
        self.app,self.simulation=app,simulation
        self.config=app.config['V1_SETTINGS'];self.closed=threading.Event();self.lock=threading.RLock()
        self.frames={};self.captures={};self.images={};self.qr_inputs=[];self.inspection_override=None
        self.jpeg_cache={};self.jpeg_locks={camera:threading.Lock() for camera in ('cam1','cam2','cam3','cam4')}
        try:self.plugin=importlib.import_module(self.config['vision_module']) if self.config.get('vision_module') else None
        except ImportError:self.plugin=None
        self.profile=self.config.get('calibration_profile',{})
        self.qr=QrRoi(self,Path(app.config.get('ORDER_DB','unused.sqlite3')).parent/'qr-roi.json')
        self.auto_inspector=None
        # PYTHON keeps the onnxruntime AutomaticInspector; CSHARP runs RobotCamera.exe on the same CAM1 frame.
        self.inspection_engine=self.config.get('inspection_engine','PYTHON')
        self.inspection_worker=None;self.inspection_task=None
        self.inspection_preview_owner=None;self.inspection_preview=None
        self.inspection_preview_until=None
        if not self.simulation and self.inspection_camera=='cam1' and self.config.get('vision_profile_approved') is True:
            try:
                folder=self.qr.path.parent/'assembly-vision'
                if self.inspection_engine=='CSHARP':
                    from assembly_vision.csharp_inspector import CSharpInspector
                    self.auto_inspector=CSharpInspector.from_settings(folder,self.config,SERVER_ROOT)
                    # The external process must not stall the control loop that keeps LINE alive.
                    self.inspection_worker=ThreadPoolExecutor(max_workers=1,thread_name_prefix='cam1-csharp-inspection')
                elif self.inspection_engine=='PYTHON':
                    from assembly_vision.inspection import AutomaticInspector
                    self.auto_inspector=AutomaticInspector.from_directory(folder,rotation=self.config.get('inspection_rotation',0))
                else:
                    app.logger.error('Unknown inspection_engine: %s',self.inspection_engine)
            except Exception:
                app.logger.exception('CAM1 automatic inspection could not load the model or reference')

    def start(self):
        if self.simulation:return
        self.qr.start()
        grouped={}
        for camera,index in self.config.get('camera_indices',{}).items():
            if camera in ('cam1','cam2','cam3','cam4') and type(index) is int:
                grouped.setdefault(index,[]).append(camera)
        for index,cameras in grouped.items():
            cameras.sort()
            threading.Thread(target=self.capture,args=(cameras[0],index,tuple(cameras[1:])),daemon=True).start()

    def capture(self,camera,index,aliases=()):
        while not self.closed.is_set():
            cap=cv2.VideoCapture(index,cv2.CAP_DSHOW) if __import__('os').name=='nt' else cv2.VideoCapture(index)
            try:
                defaults=dict(width=1920,height=1080,fps=30,fourcc='MJPG') if camera=='cam1' else {}
                profile={**defaults,**self.config.get('camera_profiles',{}).get(camera,{})}
                cap.set(cv2.CAP_PROP_FRAME_WIDTH,profile.get('width',640));cap.set(cv2.CAP_PROP_FRAME_HEIGHT,profile.get('height',480))
                if profile.get('fps'):cap.set(cv2.CAP_PROP_FPS,profile['fps'])
                # DirectShow renegotiates the format when FPS/size change. Apply codec last.
                if profile.get('fourcc'):cap.set(cv2.CAP_PROP_FOURCC,cv2.VideoWriter_fourcc(*profile['fourcc']))
                while not self.closed.is_set() and cap.isOpened():
                    acquisition_started=time.monotonic()
                    ok,frame=cap.read()
                    if not ok:break
                    sample=(acquisition_started,frame.copy(),uid(),now())
                    with self.lock:
                        for name in (camera,*aliases):self.frames[name]=sample
                    if camera=='cam1':self.qr.capture_tick()
            finally:cap.release()
            self.closed.wait(1)

    def frame_data(self,camera):
        if self.simulation:
            frame=np.full((480,640,3),235,np.uint8)
            cv2.putText(frame,'SIMULATED '+camera.upper(),(35,225),cv2.FONT_HERSHEY_SIMPLEX,.9,(55,65,90),2)
            return frame,uid(),now()
        with self.lock:
            value=self.frames.get(camera)
            if value and time.monotonic()-value[0]<2:return value[1].copy(),value[2],value[3]
        return None,None,None

    def frame(self,camera):
        return self.jpeg(camera)[0]

    def jpeg(self,camera):
        # One JPEG encoding per captured frame, including concurrent WPF viewers.
        with self.jpeg_locks[camera]:
            if camera=='cam3':
                with self.lock:
                    if self.inspection_preview is not None:
                        if self.inspection_preview_until is None or time.monotonic()<self.inspection_preview_until:
                            return self.inspection_preview
                        self.inspection_preview=self.inspection_preview_until=None
            frame,frame_id,captured=self.frame_data(camera)
            if frame is None:return None,None
            cached=self.jpeg_cache.get(camera)
            if cached and cached[0]==frame_id:return cached[1],cached[2]
            # Logical cameras on one physical device (e.g. CAM3 showing CAM1) share one encoding per frame.
            shared=next((value for value in list(self.jpeg_cache.values()) if value[0]==frame_id),None)
            if shared:
                self.jpeg_cache[camera]=shared;return shared[1],shared[2]
            ok,encoded=cv2.imencode('.jpg',frame)
            if not ok:return None,None
            data=encoded.tobytes();self.jpeg_cache[camera]=(frame_id,data,captured)
            return data,captured

    def ready(self):
        if self.simulation:return dict.fromkeys(('cam1','cam2','cam3','cam4'),True)
        with self.lock:
            now_monotonic=time.monotonic()
            return {camera:camera in self.frames and now_monotonic-self.frames[camera][0]<2
                    for camera in ('cam1','cam2','cam3','cam4')}

    def assembly_ready(self):
        if self.simulation:return True
        profile=self.profile
        calibrated=profile.get('approved') is True and isinstance(profile.get('calibration_id'),str) and bool(profile.get('pose_max_age_ms')) and set(profile.get('bounds',{}))=={'x_mm','y_mm','z_mm','rx_deg','ry_deg','rz_deg'}
        return self.ready()['cam2'] and bool(self.plugin and calibrated and hasattr(self.plugin,'locate_assembly'))

    @property
    def inspection_camera(self):
        camera=self.config.get('inspection_camera')
        if camera=='cam1' and self.config.get('auto_inspection') is True:return camera
        return 'cam3' if camera=='cam3' else None

    def inspection_ready(self):
        if self.simulation:return True
        camera=self.inspection_camera
        if not camera or self.config.get('vision_profile_approved') is not True:return False
        if camera=='cam1':
            with self.lock:
                sample=self.frames.get(camera)
                return bool(self.auto_inspector is not None and sample and time.monotonic()-sample[0]<2
                            and self.auto_inspector.accepts_frame(sample[1]))
        return getattr(self.plugin,'inspect_product',None) is not None and self.ready()[camera]

    def read_feed_qr(self,cycle,read_id,attempt,sample=None):
        if self.simulation:
            if self.qr_inputs:pallet=self.qr_inputs.pop(0)
            else:
                with self.app.app_context(),transaction() as db:
                    row=db.execute("SELECT pallet_id FROM V1_PALLETS WHERE stage='READY' AND cycle_id IS NULL ORDER BY pallet_id LIMIT 1").fetchone()
                    pallet=row[0] if row else None
            return dict(frame_id=uid(),pallet_id=pallet,attempt=attempt,read_id=read_id)
        # Process reads the current frame through the same ROI/CLAHE decoder.
        # Live preview results never trigger binding or motor commands.
        result=self.qr.read_now(sample) if sample is not None else self.qr.read_now()
        return dict(frame_id=result['frame_id'],pallet_id=result['pallet_id'],attempt=attempt,read_id=read_id)

    @property
    def part_order(self):
        if self.simulation:return ['HEAD','LEFT','RIGHT']
        return self.profile.get('part_order') if self.profile.get('approved') is True else None

    def process_frame(self,camera,after):
        if self.simulation:return self.frame_data(camera)
        with self.lock:
            frame=self.frames.get(camera)
            if frame and frame[0]>after and time.monotonic()-frame[0]<2:
                return frame[1].copy(),frame[2],frame[3]
        return None

    def collect_frames(self,camera,first_frame_id,count):
        """Waits for count later, distinct frames of camera while the product stays stopped at IR1.

        Runs on the C# worker thread only. Returns fewer frames on timeout; the inspector then keeps
        empty slots UNKNOWN instead of confirming a missing part.
        """
        interval_ms=self.config.get('inspection_frame_interval_ms',150)
        timeout=self.config.get('inspection_frame_timeout_seconds',3)
        require(type(interval_ms) in (int,float) and 0<=interval_ms<=1000,
                'inspection_frame_interval_ms는 0~1000 사이 숫자여야 합니다.',422,'UNSUPPORTED_VERSION')
        require(type(timeout) in (int,float) and 0<=timeout<=10,
                'inspection_frame_timeout_seconds는 0~10 사이 숫자여야 합니다.',422,'UNSUPPORTED_VERSION')
        interval=interval_ms/1000
        # perf_counter bounds the wait; frame freshness still uses the camera's monotonic stamps.
        started=last=time.perf_counter()
        deadline=started+timeout
        seen={first_frame_id};frames=[]
        while len(frames)<count and time.perf_counter()<deadline and not self.closed.is_set():
            with self.lock:
                value=self.frames.get(camera)
                fresh=bool(value and value[2] not in seen and time.monotonic()-value[0]<2)
                if fresh and time.perf_counter()>=last+interval:
                    seen.add(value[2]);frames.append(value[1].copy());last=time.perf_counter()
                    continue
            time.sleep(.03)
        return frames

    def locate_assembly(self,cycle,specification,sample=None):
        frame,frame_id,captured=sample if sample is not None else self.frame_data('cam2')
        require(frame is not None,'CAM2 촬영 대기',503,'DEVICE_UNAVAILABLE')
        if self.simulation:
            pose=dict(frame='ROBOT_BASE',tool_frame='GRIP_CENTER',calibration_id='SIMULATION_ONLY',
                      x_mm=0,y_mm=0,z_mm=0,rx_deg=0,ry_deg=0,rz_deg=0,captured_at=captured)
            return dict(spec=specification,points={k:pose.copy() for k in ('head_pick','head_place','left_pick','left_place','right_pick','right_place')})
        require(self.assembly_ready(),'승인된 좌표 보정과 카메라 2 준비가 필요합니다.',503,'DEVICE_UNAVAILABLE')
        poses=self.plugin.locate_assembly(cycle_id=cycle,spec=specification,calibration_id=self.profile['calibration_id'],camera_id='cam2',frame=frame,frame_id=frame_id,captured_at=captured)
        from .contracts import pose_set
        pose_set(poses)
        require(poses['spec']==specification and all(p['captured_at']==captured for p in poses['points'].values()),'CAM2 주문 사양·프레임 시각 불일치',422,'STALE_CALIBRATION')
        return poses

    def validate_poses(self,poses):
        if self.simulation:return
        profile=self.profile
        require(profile.get('approved') is True and profile.get('pose_max_age_ms') and profile.get('bounds'),'승인된 보정·작업 공간 프로필이 필요합니다.',422,'STALE_CALIBRATION')
        for pose in poses['points'].values():
            require(pose['calibration_id']==profile['calibration_id'],'보정 ID가 다릅니다.',422,'STALE_CALIBRATION')
            age=(datetime.now(timezone.utc)-datetime.fromisoformat(pose['captured_at'].replace('Z','+00:00'))).total_seconds()*1000
            require(0<=age<=profile['pose_max_age_ms'],'좌표 유효 시간이 지났습니다.',422,'STALE_CALIBRATION')
            for key,limits in profile['bounds'].items():require(limits[0]<=pose[key]<=limits[1],'승인 작업 공간 밖의 좌표입니다.',422,'STALE_CALIBRATION')

    def inspect_product(self,cycle,inspection,specification,pallet,sample=None,*,publish_preview=None):
        camera=self.inspection_camera or ('cam3' if self.simulation else None)
        if camera is None:return None
        frame,frame_id,captured=sample if sample is not None else self.frame_data(camera)
        if frame is None:return None
        if self.simulation:
            data=dict(inspection_id=inspection,cycle_id=cycle,frame_id=frame_id,captured_at=captured,image_ref=uid(),model_version='SIMULATION_ONLY',calibration_id='SIMULATION_ONLY',qr_read=pallet,
                head=dict(observation='SEEN',observed_id=specification['target_head_id'],confidence=1),
                left=dict(observation='SEEN',observed_id=specification['target_arm_l_id'],confidence=1),
                right=dict(observation='SEEN',observed_id=specification['target_arm_r_id'],confidence=1))
            if self.inspection_override:self.inspection_override(data)
        else:
            require(self.inspection_ready(),'승인된 검사 카메라와 비전 프로필이 필요합니다.',503,'DEVICE_UNAVAILABLE')
            if camera=='cam1':
                qr=self.qr.read_now((frame,frame_id,captured))
                extra=dict(spec=specification) if self.inspection_engine=='CSHARP' else {}
                indices=self.config.get('camera_indices',{})
                if publish_preview is not None and 'cam1' in indices and indices['cam1']==indices.get('cam3'):
                    def preview(image,detections,rotation=None):
                        publish_preview(image,detections,rotation,captured)
                    extra['preview']=preview
                if self.inspection_engine=='CSHARP' and self.inspection_worker is not None:
                    # Three distinct CAM1 frames of the same IR1 stop; the first one stays the inspection record.
                    extra['extra_frames']=self.collect_frames(camera,frame_id,INSPECTION_FRAMES-1)
                data=self.auto_inspector.inspect_product(cycle_id=cycle,inspection_id=inspection,frame=frame,
                    frame_id=frame_id,captured_at=captured,qr_read=qr['pallet_id'],**extra)
            else:
                data=self.plugin.inspect_product(cycle_id=cycle,inspection_id=inspection,camera_id=camera,frame=frame,frame_id=frame_id,captured_at=captured)
        require(data['frame_id']==frame_id and data['captured_at']==captured,'동일 프레임 검사 결과가 아닙니다.',409,'CONFLICT')
        with self.lock:self.images[data['image_ref']]=cv2.imencode('.jpg',frame)[1].tobytes()
        return data

    def _run_with_preview(self,owner,work):
        def publish(frame,detections,rotation,captured):
            with self.lock:
                if self.inspection_preview_owner is not owner:return
            try:
                # Draw text in the upright CAM3 view, then return a raw-orientation JPEG.
                transform={
                    None:cv2.ROTATE_90_CLOCKWISE,
                    cv2.ROTATE_90_CLOCKWISE:None,
                    cv2.ROTATE_180:cv2.ROTATE_90_COUNTERCLOCKWISE,
                    cv2.ROTATE_90_COUNTERCLOCKWISE:cv2.ROTATE_180,
                }[rotation]
                preview=frame.copy() if transform is None else cv2.rotate(frame,transform)
                height,width=preview.shape[:2]
                thickness=max(2,round(min(height,width)/300))
                for (left,top,right,bottom),label,missing in detections:
                    color=(45,45,236) if missing else (40,235,170)
                    if transform==cv2.ROTATE_90_CLOCKWISE:
                        left,top,right,bottom=1-bottom,left,1-top,right
                    elif transform==cv2.ROTATE_90_COUNTERCLOCKWISE:
                        left,top,right,bottom=top,1-right,bottom,1-left
                    elif transform==cv2.ROTATE_180:
                        left,top,right,bottom=1-right,1-bottom,1-left,1-top
                    x1,y1=max(0,round(left*width)),max(0,round(top*height))
                    x2,y2=min(width-1,round(right*width)-1),min(height-1,round(bottom*height)-1)
                    if x1<=x2 and y1<=y2:
                        cv2.rectangle(preview,(x1,y1),(x2,y2),color,thickness)
                        scale=max(.55,min(height,width)/1450)
                        (label_width,label_height),baseline=cv2.getTextSize(label,cv2.FONT_HERSHEY_SIMPLEX,scale,2)
                        label_x=max(0,min(x1,width-label_width-8))
                        label_y=max(label_height+4,min(y1-5,height-baseline-4))
                        cv2.rectangle(preview,(label_x,label_y-label_height-4),
                                      (label_x+label_width+8,label_y+baseline+2),color,cv2.FILLED)
                        ink=(255,255,255) if missing else (20,20,20)
                        cv2.putText(preview,label,(label_x+4,label_y),cv2.FONT_HERSHEY_SIMPLEX,scale,ink,2,cv2.LINE_AA)
                preview=cv2.rotate(preview,cv2.ROTATE_90_COUNTERCLOCKWISE)
                ok,encoded=cv2.imencode('.jpg',preview)
            except cv2.error:
                self.app.logger.warning('CAM3 inspection preview could not be encoded',exc_info=True)
                return
            if ok:
                with self.lock:
                    if self.inspection_preview_owner is owner:
                        self.inspection_preview=(encoded.tobytes(),captured)
        completed=False
        try:
            result=work(publish)
            completed=result is not None
            return result
        finally:
            with self.lock:
                if self.inspection_preview_owner is owner:
                    self.inspection_preview_owner=None
                    if completed and self.inspection_preview is not None:
                        # Keep the inspected frame visible briefly even when inference
                        # completes between two requests from the dashboard.
                        self.inspection_preview_until=time.monotonic()+INSPECTION_PREVIEW_SECONDS
                    else:
                        self.inspection_preview=self.inspection_preview_until=None

    def run_inspection(self,key,work):
        """Runs work with a transient preview, inline or once on the C# worker.

        The key identifies the attempt (job, PAUSE/RESUME generation and frame baseline). Returns
        INSPECTION_PENDING until that attempt's result is ready. A different key discards older work,
        so a result started before a pause is never returned for a later attempt.
        """
        if self.inspection_worker is None:
            with self.lock:
                self.inspection_preview=self.inspection_preview_until=None
                self.inspection_preview_owner=owner=object()
            return self._run_with_preview(owner,work)
        with self.lock:
            task=self.inspection_task
            if task is None or task[0]!=key:
                self.inspection_preview=self.inspection_preview_until=None
                self.inspection_preview_owner=owner=object()
                self._drop_task(task)
                self.inspection_task=(key,self.inspection_worker.submit(self._run_with_preview,owner,work))
                return INSPECTION_PENDING
            if not task[1].done():return INSPECTION_PENDING
            self.inspection_task=None
        return task[1].result()

    def invalidate_inspection_preview(self):
        """Hide the CAM3 preview and revoke publication by the current worker."""
        with self.lock:
            self.inspection_preview_owner=self.inspection_preview=None
            self.inspection_preview_until=None

    def discard_inspection(self):
        """Forgets running or finished background work, e.g. when the plant leaves RUNNING."""
        with self.lock:
            self.invalidate_inspection_preview()
            self._drop_task(self.inspection_task);self.inspection_task=None

    def _drop_task(self,task):
        if task is None:return
        task[1].cancel()
        def release(future):
            try:data=future.result()
            except BaseException:return
            if isinstance(data,dict) and data.get('image_ref'):self.release_image(data['image_ref'])
        task[1].add_done_callback(release)

    def inspection_image(self,image_ref):
        with self.lock:return self.images.get(image_ref)

    def release_image(self,image_ref):
        with self.lock:self.images.pop(image_ref,None)

    def close(self):
        self.closed.set();self.qr.close()
        self.discard_inspection()
        if self.inspection_worker is not None:self.inspection_worker.shutdown(wait=False,cancel_futures=True)
