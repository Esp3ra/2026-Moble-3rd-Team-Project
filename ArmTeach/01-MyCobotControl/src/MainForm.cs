using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.Text.Json;

namespace MyCobotControl;

internal sealed class MainForm : Form
{
    private readonly BridgeClient _bridge;
    private readonly TextBox _host = new() { Text = "192.0.2.25", Width = 130, Name = "Host" };
    private readonly NumericUpDown _port = Number(1, 65535, 9000, 78);
    private readonly CheckBox _simulate = new() { Text = "모의장치", AutoSize = true, Name = "Simulation" };
    private readonly NumericUpDown _speed = Number(1, 100, 25, 66);
    private readonly NumericUpDown _tolerance = Number(.5m, 5, 2, 66, 1);
    private readonly NumericUpDown _temperature = Number(40, 70, 60, 66);
    private readonly NumericUpDown _jointStep = Number(.1m, 10, 1, 66, 1);
    private readonly NumericUpDown _xyzStep = Number(1, 30, 5, 66);
    private readonly NumericUpDown _gripValue = Number(0, 100, 99, 68);
    private readonly NumericUpDown _cycles = Number(1, 20, 1, 62);
    private readonly Label[] _actual = Enumerable.Range(0, 6).Select(_ => Label("—", true)).ToArray();
    private readonly Label[] _temps = Enumerable.Range(0, 6).Select(_ => Label("—")).ToArray();
    private readonly NumericUpDown[] _targets = [Number(-168,168,0,88,2),Number(-140,140,0,88,2),Number(-150,150,0,88,2),Number(-150,150,0,88,2),Number(-155,160,0,88,2),Number(-180,180,0,88,2)];
    private readonly bool[] _editedTargets = new bool[6];
    private bool _syncTargets;
    private readonly ComboBox _bodyPose = new() { DropDownStyle=ComboBoxStyle.DropDownList, Width=220, Name="BodyPose" };
    private readonly NumericUpDown _bodyHeight=Number(5,30,20,68);
    private readonly NumericUpDown _bodySpeed=Number(1,100,8,68);
    private readonly NumericUpDown _bodyTolerance=Number(.2m,3,1,68,1);
    private readonly Label _bodyStatus=Label("집기 위치를 선택하세요.");
    private Button _pickBody=null!, _liftBody=null!;
    private readonly Label _connection = Label("연결 안 됨", true);
    private readonly Label _torque = Label("토크 상태 미확인");
    private readonly Label _gripState = Label("집게: —");
    private readonly Label _coords = Label("SDK 좌표: —");
    private readonly Label _progress = Label("연결 후 현재 상태를 확인하세요.");
    private readonly Label _poseMode = Label("실물 위치 목록");
    private readonly TextBox _name = new() { Text = "새 위치", Width = 200, Name = "PoseName" };
    private readonly TextBox _poseDetail = new() { Multiline = true, ReadOnly = true, Height = 65, Dock = DockStyle.Fill, ScrollBars = ScrollBars.Vertical, BackColor = Color.White };
    private readonly TextBox _log = new() { Multiline = true, ReadOnly = true, Dock = DockStyle.Fill, ScrollBars = ScrollBars.Vertical, BackColor = Color.FromArgb(245, 248, 251), Name = "ActivityLog" };
    private readonly DataGridView _poseGrid = Grid("SavedPoses");
    private readonly DataGridView _stepGrid = Grid("SequenceSteps");
    private readonly ComboBox _sequencePose = new() { DropDownStyle = ComboBoxStyle.DropDownList, Width = 235, Name = "SequencePose" };
    private BindingList<PoseItem> _poses = [];
    private readonly BindingList<SequenceStep> _steps = [];
    private readonly List<Control> _connectedControls = [];
    private readonly List<Control> _idleControls = [];
    private readonly System.Windows.Forms.Timer _timer = new() { Interval = 1000 };
    private RobotState _state = new();
    private int _actions;
    private bool _polling, _closing, _closed, _initializedTargets;
    private string? _selectAfterRefresh;
    private bool _restoringSequence;
    private readonly ToolTip _tips = new();

    internal MainForm(bool simulate, string? dataDirectory = null)
    {
        _bridge = new BridgeClient(dataDirectory);
        Text = "MyCobot 위치 기억 · 수동 제어 · 순서 테스트";
        Name = "MyCobotControlMain";
        Font = new Font("맑은 고딕", 9F);
        AutoScaleMode = AutoScaleMode.Dpi;
        BackColor = Color.FromArgb(239, 244, 248);
        var work = Screen.PrimaryScreen?.WorkingArea ?? new Rectangle(0,0,1400,950);
        Size = new Size(Math.Min(1320, work.Width - 35), Math.Min(910, work.Height - 35));
        MinimumSize = new Size(Math.Min(1000, work.Width - 30), Math.Min(690, work.Height - 30));
        StartPosition = FormStartPosition.CenterScreen;
        KeyPreview = true;
        _simulate.Checked = simulate;
        _speed.Name = "Speed";
        _tips.SetToolTip(_temperature, "제조사의 과열 한계가 아닌 사용자가 정하는 시험 중단 온도입니다.");
        _tips.SetToolTip(_tolerance, "도착 각도 판정값입니다. 허용 오차를 늘려도 책상 접촉이나 충돌이 해결되지는 않습니다.");

        var root = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 1, RowCount = 6, Padding = new Padding(12) };
        root.ColumnStyles.Add(new ColumnStyle(SizeType.Percent,100));
        root.RowStyles.Add(new RowStyle(SizeType.AutoSize));
        root.RowStyles.Add(new RowStyle(SizeType.AutoSize));
        root.RowStyles.Add(new RowStyle(SizeType.AutoSize));
        root.RowStyles.Add(new RowStyle(SizeType.Percent,100));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute,125));
        root.RowStyles.Add(new RowStyle(SizeType.AutoSize));
        Controls.Add(root);

        var connectionBar = Flow();
        connectionBar.Controls.AddRange([Label("IP"), _host, Label("포트"), _port, _simulate]);
        var connect = Button("연결", async () => await ConnectAsync(), "Connect");
        var disconnect = Button("연결 끊기", async () => { var result = await _bridge.RequestAsync("disconnect"); ApplyState(result); }, "Disconnect");
        var server = Button("Pi 서버 시작", async () => { await _bridge.RequestAsync("server_start", new { ssh_target = "mycobot" }); Log("서버 시작 요청 완료. 연결 버튼으로 접속하세요."); }, "StartPiServer");
        _idleControls.AddRange([connect, disconnect, server]);
        connectionBar.Controls.AddRange([connect,disconnect,server]);
        var stop = Button("■ STOP  (Esc)", StopAsync, "Stop", interrupt:true);
        stop.BackColor = Color.FromArgb(183, 38, 47); stop.ForeColor = Color.White;
        stop.Font = new Font(Font,FontStyle.Bold); stop.Width = 150; stop.Height = 38;
        connectionBar.Controls.Add(stop);
        root.Controls.Add(connectionBar,0,0);

        var stateBar = Flow();
        stateBar.Controls.AddRange([_connection,Label("  |  "),_torque,Label("  |  "),_gripState]);
        root.Controls.Add(stateBar,0,1);
        var controlBar = Flow();
        controlBar.Controls.AddRange([Label("속도 1~100"),_speed,Label("도착 오차 °"),_tolerance,Label("시험 중단 °C"),_temperature]);
        var home = MotionButton("전체 0°", "home", "Home");
        var hold = MotionButton("자세 유지 ON", "hold", "Hold");
        var release = Button("RELEASE · 손으로 배치", async () => { var result = await _bridge.RequestAsync("release"); ApplyState(result); }, "Release",interrupt:true);
        release.BackColor = Color.FromArgb(255, 225, 158); release.Width = 190;
        _connectedControls.Add(release);
        controlBar.Controls.AddRange([home,hold,release]);
        root.Controls.Add(controlBar,0,2);

        var tabs = new TabControl { Dock = DockStyle.Fill, Name = "ControlTabs" };
        var manualTab = new TabPage("수동 제어 · 위치 기억") { BackColor = BackColor, AutoScroll = true };
        var sequenceTab = new TabPage("순서대로 테스트") { BackColor = BackColor };
        var bodyTab = new TabPage("몸통 집기") { BackColor=BackColor, AutoScroll=true };
        tabs.TabPages.AddRange([manualTab,bodyTab,sequenceTab]); root.Controls.Add(tabs,0,3);
        BuildManual(manualTab); BuildBodyPick(bodyTab); BuildSequence(sequenceTab);
        root.Controls.Add(_log,0,4); root.Controls.Add(_progress,0,5);
        _bridge.EventReceived += (name,data) => Ui(() => ReceiveEvent(name,data));
        _bridge.Diagnostic += text => Ui(() => Log("제어: "+text));
        _timer.Tick += async (_,_) => await PollAsync();
        Shown += async (_,_) => { RestoreSession(); await ActionAsync(RefreshPosesAsync); _timer.Start(); };
        _steps.ListChanged += (_,_) => SaveSession();
        _stepGrid.CellEndEdit += (_,_) => SaveSession();
        _speed.ValueChanged += (_,_) => SaveSession();
        _cycles.ValueChanged += (_,_) => SaveSession();
        _simulate.CheckedChanged += (_,_) => RestoreSession(clearWhenMissing:true);
        FormClosing += ClosingAsync;
        KeyDown += async (_,e) => { if (e.KeyCode == Keys.Escape) { e.Handled=true; e.SuppressKeyPress=true; await ActionAsync(StopAsync,true); } };
        UpdateEnabled();
        // Controls are constructed in 96-DPI logical units. Setting the design
        // baseline after construction lets WinForms scale table columns as well
        // as fonts on the user's high-DPI display.
        AutoScaleDimensions = new SizeF(96F,96F);
        PerformAutoScale();
        Size = new Size(Math.Min(Width,work.Width-30),Math.Min(Height,work.Height-30));
        MinimumSize = new Size(Math.Min(MinimumSize.Width,work.Width-30),Math.Min(MinimumSize.Height,work.Height-30));
    }

    private void BuildManual(TabPage page)
    {
        var layout = new TableLayoutPanel { Dock = DockStyle.Top, AutoSize = true, ColumnCount = 2, Padding = new Padding(6) };
        layout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent,55)); layout.ColumnStyles.Add(new ColumnStyle(SizeType.Percent,45));
        page.Controls.Add(layout);
        var left = Stack(); var right = Stack(); layout.Controls.Add(left,0,0); layout.Controls.Add(right,1,0);
        left.Controls.Add(Heading("6축 현재 각도 / 목표 각도"));
        var motors = new TableLayoutPanel { AutoSize=true,Dock=DockStyle.Top,ColumnCount=7,RowCount=7,BackColor=Color.White,Padding=new Padding(7) };
        foreach (var width in new[] { 36F,70,98,68,48,48,74 }) motors.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute,width));
        foreach (var (text,index) in new[] { "축","현재 °","목표 °","온도 °C","−","+","이동" }.Select((text,index)=>(text,index))) motors.Controls.Add(Label(text,true),index,0);
        for (var i=0;i<6;i++)
        {
            var index=i;
            motors.Controls.Add(Label("J"+(i+1),true),0,i+1); motors.Controls.Add(_actual[i],1,i+1); motors.Controls.Add(_targets[i],2,i+1); motors.Controls.Add(_temps[i],3,i+1);
            _targets[i].Name="JointTarget"+(i+1);
            _targets[i].ValueChanged += (_,_) => { if (!_syncTargets) _editedTargets[index] = true; };
            var minus=Button("−",()=>AdjustJointAsync(index,"jog",new {joint=index+1,delta=-(double)_jointStep.Value}),"JointMinus"+(i+1)); minus.Width=40;
            var plus=Button("+",()=>AdjustJointAsync(index,"jog",new {joint=index+1,delta=(double)_jointStep.Value}),"JointPlus"+(i+1)); plus.Width=40;
            var move=Button("축 이동",()=>AdjustJointAsync(index,"single",new {joint=index+1,value=(double)_targets[index].Value}),"JointMove"+(i+1)); move.Width=72;
            foreach (var b in new[]{minus,plus,move}) { b.AutoSize=false; b.MinimumSize=new Size(0,30); b.Dock=DockStyle.Fill; }
            motors.Controls.Add(minus,4,i+1); motors.Controls.Add(plus,5,i+1); motors.Controls.Add(move,6,i+1);
            _connectedControls.AddRange([minus,plus,move,_targets[i]]);
        }
        left.Controls.Add(motors);
        var jointBar=Flow(); jointBar.Controls.AddRange([Label("각도 조그 °"),_jointStep]);
        jointBar.Controls.Add(Button("현재 → 목표 칸",()=>{CopyCurrentTargets();return Task.CompletedTask;},"CopyCurrent"));
        var moveAll=Button("편집한 목표 함께 이동",async()=>
        {
            var edited = Enumerable.Range(0,6).Where(i=>_editedTargets[i]).Select(i=>i+1).ToArray();
            var result = await _bridge.RequestAsync("move_angles", Args(new {angles=_targets.Select(x=>(double)x.Value).ToArray(),edited_joints=edited}));
            Array.Clear(_editedTargets);
            ApplyState(result);
        },"MoveAll");
        _connectedControls.Add(moveAll); jointBar.Controls.Add(moveAll); left.Controls.Add(jointBar);
        left.Controls.Add(_coords);
        var xyz=Flow(); xyz.Controls.AddRange([Label("XYZ 조그 mm"),_xyzStep]);
        foreach (var (axis,name) in new[] { (0,"X"),(1,"Y"),(2,"Z") })
            foreach (var sign in new[] {-1,1})
            {
                var capturedAxis=axis; var capturedSign=sign;
                var b=Button(name+(sign<0?" −":" +"),async()=>await _bridge.RequestAsync("jog_xyz",Args(new {axis=capturedAxis,delta=capturedSign*(double)_xyzStep.Value})),name+(sign<0?"Minus":"Plus"));
                b.Width=57; if(axis==2&&sign>0) b.BackColor=Color.FromArgb(202,235,220);
                xyz.Controls.Add(b); _connectedControls.Add(b);
            }
        left.Controls.Add(xyz);
        left.Controls.Add(Heading("집게 제어"));
        var grip=Flow();
        foreach (var (text,action) in new[] {("열기 99","open"),("닫기","close"),("집게 STOP","stop")})
        {
            var b=Button(text,async()=>await _bridge.RequestAsync("gripper",Args(new {action})),"Gripper"+action);
            grip.Controls.Add(b);_connectedControls.Add(b);
        }
        left.Controls.Add(grip);
        var gripValue=Flow();gripValue.Controls.AddRange([Label("개도 명령 0~100"),_gripValue]);
        var gripMove=Button("개도값 설정",async()=>await _bridge.RequestAsync("gripper",Args(new {action="value",value=(int)_gripValue.Value})),"GripperValue");
        _connectedControls.Add(gripMove);gripValue.Controls.Add(gripMove);left.Controls.Add(gripValue);
        var hint=Label("집게를 연 상태에서도 책상에 닿지 않게 높이를 잡고 저장하세요.\nRELEASE 후에는 팔을 받쳐서 배치하세요.");
        hint.ForeColor=Color.FromArgb(89,93,102);left.Controls.Add(hint);

        right.Controls.Add(Heading("저장 위치"));right.Controls.Add(_poseMode);
        _poseGrid.Height=215;_poseGrid.Dock=DockStyle.Top;_poseGrid.ReadOnly=true;
        _poseGrid.Columns.Add(new DataGridViewTextBoxColumn{DataPropertyName="Name",HeaderText="이름",AutoSizeMode=DataGridViewAutoSizeColumnMode.Fill,MinimumWidth=120});
        _poseGrid.Columns.Add(new DataGridViewTextBoxColumn{DataPropertyName="Condition",HeaderText="확인 상태",Width=105});
        _poseGrid.Columns.Add(new DataGridViewTextBoxColumn{DataPropertyName="Gripper",HeaderText="개도(raw)",Width=82});
        _poseGrid.SelectionChanged+=(_,_)=>SelectPose();
        _poseGrid.DataBindingComplete+=(_,_)=>
        {
            foreach(DataGridViewRow row in _poseGrid.Rows)
                if(row.DataBoundItem is PoseItem pose&&pose.NeedsReteach)row.DefaultCellStyle.ForeColor=Color.FromArgb(172,56,38);
        };
        right.Controls.Add(_poseGrid);right.Controls.Add(_poseDetail);
        var naming=Flow();naming.Controls.AddRange([Label("기억할 이름"),_name]);right.Controls.Add(naming);
        var save=Flow();
        var fresh=Button("현재 위치 새로 기억",()=>CaptureAsync(false),"CaptureNew");
        var overwrite=Button("선택 위치 덮어 기억",()=>CaptureAsync(true),"CaptureOverwrite");
        _connectedControls.AddRange([fresh,overwrite]);save.Controls.AddRange([fresh,overwrite]);right.Controls.Add(save);
        var poseActions=Flow();
        var go=Button("선택 위치로 이동",async()=>
        {
            var pose=SelectedPose()??throw new InvalidOperationException("위치를 선택하세요.");
            await _bridge.RequestAsync("move_pose",Args(new {id=pose.Id}));
        },"MoveSelectedPose");
        _connectedControls.Add(go);poseActions.Controls.Add(go);
        var delete=Button("선택 삭제",async()=>
        {
            var pose=SelectedPose();if(pose is null)return;
            if(MessageBox.Show(this,$"'{pose.Name}' 저장 위치를 삭제할까요?","위치 삭제",MessageBoxButtons.YesNo,MessageBoxIcon.Question)!=DialogResult.Yes)return;
            await _bridge.RequestAsync("delete_pose",new{id=pose.Id});await RefreshPosesAsync();
        },"DeletePose");
        _idleControls.Add(delete);poseActions.Controls.Add(delete);
        var refresh=Button("목록 새로고침",RefreshPosesAsync,"RefreshPoses");_idleControls.Add(refresh);poseActions.Controls.Add(refresh);right.Controls.Add(poseActions);
        var files=Button("좌표 저장 폴더 열기",()=>
        {
            var directory=Path.Combine(_bridge.DataDirectory,_state.Simulated?"poses-sim":"poses");Directory.CreateDirectory(directory);
            Process.Start(new ProcessStartInfo("explorer.exe"){UseShellExecute=true,ArgumentList={directory}});return Task.CompletedTask;
        },"OpenPoseFolder");right.Controls.Add(files);
    }

    private void BuildBodyPick(TabPage page)
    {
        var stack = new FlowLayoutPanel { Dock = DockStyle.Top, AutoSize = true,
            FlowDirection = FlowDirection.TopDown, WrapContents = false, Padding = new Padding(10) };
        page.Controls.Add(stack);
        stack.Controls.Add(Heading("고정 공급대에서 몸통 집기"));
        stack.Controls.Add(Label("열린 집게로 몸통을 잡을 높이와 방향을 맞춘 뒤 현재 자세를 기억하세요."));
        var teaching = Flow();
        var teach = Button("현재 자세를 몸통 집기 위치로 기억", async () =>
        {
            var saved = await _bridge.RequestAsync("capture", new {name = "몸통 집기 " + DateTime.Now.ToString("MM-dd HH시 mm분 ss초"), purpose = "body_pick"});
            await RefreshPosesAsync();
            var id = saved.GetProperty("id").GetString();
            _bodyPose.SelectedItem = _bodyPose.Items.Cast<PoseItem>().FirstOrDefault(p => p.Id == id)
                ?? throw new InvalidOperationException("기억한 위치에 사용할 수 있는 SDK 좌표가 없습니다. 자세를 다시 확인하세요.");
        }, "TeachBodyPick");
        _connectedControls.Add(teach);
        teaching.Controls.AddRange([Label("집기 위치"), _bodyPose, teach]);
        stack.Controls.Add(teaching);
        var config = Flow();
        config.Controls.AddRange([Label("상공 높이 mm"), _bodyHeight, Label("집기 속도"), _bodySpeed,
            Label("위치 오차 mm"), _bodyTolerance]);
        stack.Controls.Add(config);
        var actions = Flow();
        _pickBody = Button("열기 → 접근 → 하강 → 닫기", async () =>
        {
            if (_bodyPose.SelectedItem is not PoseItem pose || pose.NeedsReteach)
                throw new InvalidOperationException("사용할 몸통 집기 위치를 선택하세요.");
            var state = await _bridge.RequestAsync("body_pick", Args(new { id = pose.Id,
                height_mm = (double)_bodyHeight.Value, contact_speed = (int)_bodySpeed.Value,
                position_tolerance_mm = (double)_bodyTolerance.Value }));
            ApplyState(state);
            _bodyStatus.Text = "집게가 닫혔습니다. 몸통이 잡혔는지 확인하세요.";
        }, "PickBody");
        _liftBody = Button("파지 확인 · 수직 상승", async () =>
        {
            var state = await _bridge.RequestAsync("body_lift", new {grasp_confirmed = true});
            ApplyState(state);
            _bodyStatus.Text = "수직 상승 완료";
        }, "LiftBody");
        actions.Controls.AddRange([_pickBody, _liftBody]);
        stack.Controls.Add(actions);
        stack.Controls.Add(_bodyStatus);
        _bodyPose.SelectedIndexChanged += (_,_) => UpdateEnabled();
    }

    private void SetTarget(int index, double value)
    {
        _syncTargets = true;
        try { _targets[index].Value = Math.Clamp((decimal)value, _targets[index].Minimum, _targets[index].Maximum); }
        finally { _syncTargets = false; }
    }

    private async Task AdjustJointAsync(int index, string command, object args)
    {
        var result = await _bridge.RequestAsync(command, Args(args));
        _editedTargets[index] = false;
        ApplyState(result);
        if (_state.Angles is { Length: 6 } q) SetTarget(index, q[index]);
    }

    private void BuildSequence(TabPage page)
    {
        var root=new TableLayoutPanel{Dock=DockStyle.Fill,ColumnCount=1,RowCount=4,Padding=new Padding(7)};
        root.ColumnStyles.Add(new ColumnStyle(SizeType.Percent,100));
        root.RowStyles.Add(new RowStyle(SizeType.AutoSize));root.RowStyles.Add(new RowStyle(SizeType.Percent,100));root.RowStyles.Add(new RowStyle(SizeType.AutoSize));root.RowStyles.Add(new RowStyle(SizeType.AutoSize));page.Controls.Add(root);
        var add=Flow();add.Controls.Add(_sequencePose);
        foreach(var (text,kind) in new[]{("위치 추가","pose"),("위치 위 30mm","above"),("0° 추가","home"),("열기 추가","open"),("닫기 추가","close"),("대기 1초","wait"),("Z +30mm","z")})
        {
            var b=Button(text,()=>{AddStep(kind);return Task.CompletedTask;},"Add"+kind);_idleControls.Add(b);add.Controls.Add(b);
        }
        root.Controls.Add(add,0,0);
        _stepGrid.Dock=DockStyle.Fill;_stepGrid.DataSource=_steps;
        _stepGrid.Columns.Add(new DataGridViewTextBoxColumn{DataPropertyName="Label",HeaderText="실행 순서",AutoSizeMode=DataGridViewAutoSizeColumnMode.Fill,ReadOnly=true});
        _stepGrid.Columns.Add(new DataGridViewTextBoxColumn{DataPropertyName="Value",HeaderText="값 (초 / mm / 개도)",Width=180});
        _stepGrid.CellBeginEdit+=(_,e)=>
        {
            if(e.RowIndex>=0&&_steps[e.RowIndex].Kind is not("wait" or "z" or "above" or "open"))e.Cancel=true;
        };
        _stepGrid.DataError+=(_,e)=>{e.ThrowException=false;Log("숫자 값을 입력하세요.");};
        root.Controls.Add(_stepGrid,0,1);
        var actions=Flow();
        foreach(var (text,delta) in new[]{("위로",-1),("아래로",1)})
        {
            var b=Button(text,()=>{Reorder(delta);return Task.CompletedTask;},"Step"+(delta<0?"Up":"Down"));_idleControls.Add(b);actions.Controls.Add(b);
        }
        var remove=Button("단계 삭제",()=>{var i=SelectedStepIndex();if(i>=0)_steps.RemoveAt(i);return Task.CompletedTask;},"RemoveStep");_idleControls.Add(remove);actions.Controls.Add(remove);
        var example=Button("병뚜껑 4단계 예시",()=>{BottlecapExample();return Task.CompletedTask;},"BottlecapExample");_idleControls.Add(example);actions.Controls.Add(example);
        var save=Button("순서 저장",SaveSequenceAsync,"SaveSequence");var load=Button("순서 불러오기",LoadSequenceAsync,"LoadSequence");_idleControls.AddRange([save,load]);actions.Controls.AddRange([save,load]);
        actions.Controls.AddRange([Label("반복 횟수"),_cycles]);
        var run=Button("▶ 순서 실행",RunSequenceAsync,"RunSequence");run.BackColor=Color.FromArgb(190,224,242);run.Font=new Font(Font,FontStyle.Bold);_connectedControls.Add(run);actions.Controls.Add(run);root.Controls.Add(actions,0,2);
        var hint=Label("경로의 자동 충돌검증은 없습니다. 접근·들어올림 단계를 넣고 저속으로 확인하세요. STOP 또는 Esc는 남은 단계를 취소합니다.");
        hint.ForeColor=Color.FromArgb(89,93,102);root.Controls.Add(hint,0,3);
    }

    private async Task ConnectAsync()
    {
        var data=await _bridge.RequestAsync("connect",new{host=_host.Text.Trim(),port=(int)_port.Value,simulate=_simulate.Checked});
        _initializedTargets=false; Array.Clear(_editedTargets); _bodyPose.SelectedIndex=-1;
        ApplyState(data);CopyCurrentTargets();await RefreshPosesAsync();
    }

    private object Args(object? extra=null)
    {
        var values=new Dictionary<string,object?>{{"speed",(int)_speed.Value},{"tolerance",(double)_tolerance.Value},{"stop_temperature",(double)_temperature.Value}};
        if(extra is not null)
        {
            var json=JsonSerializer.SerializeToElement(extra,Wire.Json);
            foreach(var property in json.EnumerateObject())values[property.Name]=property.Value.Clone();
        }
        return values;
    }

    private async Task CaptureAsync(bool overwrite)
    {
        var pose=SelectedPose();if(overwrite&&pose is null)throw new InvalidOperationException("덮어쓸 위치를 선택하세요.");
        if(overwrite&&MessageBox.Show(this,$"'{pose!.Name}'을 현재 자세로 덮어 저장할까요?\n집게를 연 상태에서도 책상에 닿지 않는지 확인하세요.","현재 위치 기억",MessageBoxButtons.YesNo,MessageBoxIcon.Question)!=DialogResult.Yes)return;
        var saved=await _bridge.RequestAsync("capture",new{name=_name.Text.Trim(),id=overwrite?pose!.Id:null});
        _selectAfterRefresh=saved.GetProperty("id").GetString();
        await RefreshPosesAsync();
    }

    private async Task RefreshPosesAsync()
    {
        var previous=_selectAfterRefresh??SelectedPose()?.Id;
        _selectAfterRefresh=null;
        var data=await _bridge.RequestAsync("poses");
        _poses=new BindingList<PoseItem>(data.Deserialize<List<PoseItem>>(Wire.Json)??[]);
        var bodyId = (_bodyPose.SelectedItem as PoseItem)?.Id;
        _bodyPose.Items.Clear();
        foreach (var p in _poses.Where(p=>p.Purpose=="body_pick" && !p.NeedsReteach && p.Coords is {Length:6})) _bodyPose.Items.Add(p);
        _bodyPose.SelectedItem = _bodyPose.Items.Cast<PoseItem>().FirstOrDefault(p=>p.Id==bodyId);
        _poseGrid.DataSource=_poses;_sequencePose.DataSource=_poses.ToList();_sequencePose.DisplayMember="Name";
        if(previous is not null)
            foreach(DataGridViewRow row in _poseGrid.Rows)
                if(row.DataBoundItem is PoseItem p&&p.Id==previous){row.Selected=true;_poseGrid.CurrentCell=row.Cells[0];break;}
        SelectPose();
    }

    private PoseItem? SelectedPose()=>_poseGrid.CurrentRow?.DataBoundItem as PoseItem;
    private void SelectPose()
    {
        var pose=SelectedPose();if(pose is null){_poseDetail.Text="저장한 위치를 선택하세요.";return;}
        _sequencePose.SelectedItem=_poses.FirstOrDefault(x=>x.Id==pose.Id);
        _name.Text=pose.Name;
        _poseDetail.Text=string.Join(" / ",pose.Angles.Select((v,i)=>$"J{i+1} {v:F2}°"))+Environment.NewLine+
            "위치 ID: "+pose.Id+Environment.NewLine+
            (pose.NeedsReteach?"책상 접촉 또는 범위 초과 기록: 자세를 수정하고 덮어 기억하세요.":"저장 위치입니다. 이동 경로의 접촉 여부는 별도 확인이 필요합니다.");
    }

    private void CopyCurrentTargets()
    {
        if(_state.Angles is not{Length:6})return;
        Array.Clear(_editedTargets);
        for(var i=0;i<6;i++) SetTarget(i,_state.Angles[i]);
        _initializedTargets=true;
    }

    private void AddStep(string kind)
    {
        var pose=_sequencePose.SelectedItem as PoseItem;
        if(kind is "pose" or "above")
        {
            if(pose is null)throw new InvalidOperationException("저장 위치를 먼저 선택하세요.");
            _steps.Add(new SequenceStep{Kind=kind,PoseId=pose.Id,Label=pose.Name+(kind=="above"?" 위 접근":" 이동"),Value=kind=="above"?30:0});
        }
        else _steps.Add(new SequenceStep{Kind=kind,Label=kind switch{"home"=>"전체 0°","open"=>"집게 열기","close"=>"집게 닫기","wait"=>"대기","z"=>"현재 위치에서 Z 이동",_=>kind},Value=kind=="wait"?1:kind=="z"?30:kind=="open"?99:0});
    }

    private int SelectedStepIndex()=>_stepGrid.CurrentRow?.Index??-1;
    private void Reorder(int delta)
    {
        var index=SelectedStepIndex();var next=index+delta;
        if(index<0||next<0||next>=_steps.Count)return;
        var step=_steps[index];_steps.RemoveAt(index);_steps.Insert(next,step);_stepGrid.CurrentCell=_stepGrid.Rows[next].Cells[0];
    }

    private void BottlecapExample()
    {
        var pick=FindBottlecapPose(true);var place=FindBottlecapPose(false);
        var open=pick.Gripper is>=1 and<=100?(int)Math.Round(pick.Gripper.Value):99;
        _steps.Clear();
        _steps.Add(new(){Kind="home",Label="1. 전체 0°"});_steps.Add(new(){Kind="open",Label="집게 열기",Value=open});
        _steps.Add(new(){Kind="above",PoseId=pick.Id,Label="2. 집는 위치 위 접근",Value=30});
        _steps.Add(new(){Kind="pose",PoseId=pick.Id,Label="집는 위치 이동"});_steps.Add(new(){Kind="close",Label="병뚜껑 집기"});_steps.Add(new(){Kind="z",Label="집은 뒤 들어올림",Value=30});
        _steps.Add(new(){Kind="above",PoseId=place.Id,Label="3. 놓는 위치 위 이송",Value=30});_steps.Add(new(){Kind="pose",PoseId=place.Id,Label="놓는 위치로 하강"});
        _steps.Add(new(){Kind="open",Label="4. 병뚜껑 놓기",Value=open});_steps.Add(new(){Kind="z",Label="집게 들어올림",Value=30});_steps.Add(new(){Kind="home",Label="전체 0° 복귀"});
        if(pick.NeedsReteach)Log("병뚜껑 집는 위치에 책상 접촉 기록이 있습니다. 높이를 고치고 다시 저장해야 예시 순서를 실행할 수 있습니다.");
    }

    private PoseItem FindBottlecapPose(bool pick)
    {
        var candidates=_poses.Where(p=>p.Id==(pick?"bottlecap_pick":"bottlecap_place")||
            (p.Name.Contains("병뚜껑")&&p.Name.Contains(pick?"집":"놓"))).ToList();
        if(candidates.Count!=1)throw new InvalidOperationException("'병뚜껑 집는 위치'와 '병뚜껑 놓는 위치'를 중복되지 않는 이름으로 저장하세요. 다른 이름은 단계를 직접 추가할 수 있습니다.");
        return candidates[0];
    }

    private string SessionPath=>Path.Combine(_bridge.DataDirectory,"sequences",_simulate.Checked?"last_sequence_sim.json":"last_sequence_real.json");

    private void SaveSession()
    {
        if(_restoringSequence)return;
        try
        {
            var path=SessionPath;Directory.CreateDirectory(Path.GetDirectoryName(path)!);
            var data=new SequenceDocument{Speed=(int)_speed.Value,Cycles=(int)_cycles.Value,Steps=_steps.ToList()};
            File.WriteAllText(path+".tmp",JsonSerializer.Serialize(data,new JsonSerializerOptions(Wire.Json){WriteIndented=true}));
            File.Move(path+".tmp",path,true);
        }
        catch(Exception exception)when(exception is IOException or UnauthorizedAccessException){Log("순서 자동 저장 실패: "+exception.Message);}
    }

    private void RestoreSession(bool clearWhenMissing=false)
    {
        _restoringSequence=true;
        try
        {
            if(!File.Exists(SessionPath))
            {
                if(clearWhenMissing)_steps.Clear();
                return;
            }
            var data=JsonSerializer.Deserialize<SequenceDocument>(File.ReadAllText(SessionPath),Wire.Json);
            if(data is null||data.Version!=1||data.Steps.Count>100)return;
            _steps.Clear();foreach(var step in data.Steps)_steps.Add(step);
            _speed.Value=Math.Clamp(data.Speed,1,100);_cycles.Value=Math.Clamp(data.Cycles,1,20);
            Log("직전 순서를 복원했습니다. 자동 실행하지 않습니다.");
        }
        catch(Exception exception)when(exception is IOException or JsonException){Log("직전 순서 불러오기 실패: "+exception.Message);}
        finally{_restoringSequence=false;}
    }

    private async Task RunSequenceAsync()
    {
        _stepGrid.EndEdit();
        if(_steps.Count==0)throw new InvalidOperationException("실행할 순서를 추가하세요.");
        var result=await _bridge.RequestAsync("sequence",Args(new{steps=_steps.ToList(),cycles=(int)_cycles.Value}));
        if(result.TryGetProperty("state",out var state))ApplyState(state);
        Log("명령 순서 실행 완료. 실제 파지·운반 성공 여부는 눈으로 확인하세요.");
        _progress.Text="순서 실행 완료";
    }

    private Task SaveSequenceAsync()
    {
        var folder=Path.Combine(_bridge.DataDirectory,"sequences");Directory.CreateDirectory(folder);
        using var dialog=new SaveFileDialog{Filter="동작 순서 (*.json)|*.json",InitialDirectory=folder,FileName="나의_테스트_순서.json"};
        if(dialog.ShowDialog(this)==DialogResult.OK)
        {
            var document=new SequenceDocument{Speed=(int)_speed.Value,Cycles=(int)_cycles.Value,Steps=_steps.ToList()};
            File.WriteAllText(dialog.FileName,JsonSerializer.Serialize(document,new JsonSerializerOptions(Wire.Json){WriteIndented=true}));Log("순서 저장: "+dialog.FileName);
        }
        return Task.CompletedTask;
    }

    private Task LoadSequenceAsync()
    {
        using var dialog=new OpenFileDialog{Filter="동작 순서 (*.json)|*.json",InitialDirectory=Path.Combine(_bridge.DataDirectory,"sequences")};
        if(dialog.ShowDialog(this)==DialogResult.OK)
        {
            var document=JsonSerializer.Deserialize<SequenceDocument>(File.ReadAllText(dialog.FileName),Wire.Json)??throw new InvalidOperationException("순서 파일을 읽지 못했습니다.");
            if(document.Version!=1||document.Steps.Count>100)throw new InvalidOperationException("지원하지 않는 순서 파일입니다.");
            _steps.Clear();foreach(var step in document.Steps)_steps.Add(step);
            _speed.Value=Math.Clamp(document.Speed,1,100);_cycles.Value=Math.Clamp(document.Cycles,1,20);Log("순서 불러오기 완료 (자동 실행하지 않음)");
        }
        return Task.CompletedTask;
    }

    private async Task StopAsync()
    {
        _progress.Text="STOP 요청 중…";
        await _bridge.RequestAsync("stop");
        _progress.Text="STOP 처리 완료 · 토크 해제는 RELEASE 버튼";
    }

    private async Task PollAsync()
    {
        if(_actions>0||_polling||!_state.Connected||_closing)return;
        _polling=true;
        try{ApplyState(await _bridge.RequestAsync("read"));}
        catch(Exception exception){Log("조회 실패: "+exception.Message);_state.Connected=false;UpdateEnabled();_connection.Text="연결 끊김 · Pi 서버/전원 확인";}
        finally{_polling=false;}
    }

    private void ReceiveEvent(string name,JsonElement data)
    {
        if(name=="state")ApplyState(data);
        else if(name=="log")Log(data.GetProperty("message").GetString()??"");
        else if(name=="angles"&&data.TryGetProperty("angles",out var angles))UpdateAngles(angles.Deserialize<double[]>());
        else if(name=="gripper")_gripState.Text="집게(raw): "+data.GetProperty("value").ToString();
        else if(name=="progress")
        {
            var step=data.GetProperty("step").GetInt32();
            _progress.Text=$"{data.GetProperty("cycle")} / {data.GetProperty("cycles")}회 · {step+1} / {data.GetProperty("total")} 단계 · {data.GetProperty("label").GetString()}";
            if(step<_stepGrid.Rows.Count){_stepGrid.ClearSelection();_stepGrid.Rows[step].Selected=true;_stepGrid.FirstDisplayedScrollingRowIndex=step;}
        }
    }

    private void ApplyState(JsonElement data)
    {
        var state=data.Deserialize<RobotState>(Wire.Json);if(state is null)return;
        if(_state.BodyLiftPending && !state.BodyLiftPending) _bodyStatus.Text="집기 대기가 해제되었습니다.";
        if(!state.Connected) _bodyStatus.Text="장치 연결 후 집기 위치를 선택하세요.";
        _state=state;
        _connection.Text=state.Connected?(state.Simulated?"● 모의장치 연결 · 실물 명령 없음":"● 실물 연결됨") : "연결 안 됨";
        _connection.ForeColor=state.Simulated?Color.DarkOrange:state.Connected?Color.DarkGreen:Color.DimGray;
        _torque.Text=state.Torque;_gripState.Text="집게(raw): "+(state.Gripper?.ToString("0.#")??"—");
        _poseMode.Text=state.Simulated?"모의 위치 목록 · 실물 좌표와 별도 저장":"실물 위치 목록";
        UpdateAngles(state.Angles);
        for(var i=0;i<6;i++)
        {
            _temps[i].Text=state.Temps is{Length:6}?state.Temps[i].ToString("0.#"):"—";
            _temps[i].ForeColor=state.Temps is{Length:6}&&state.Temps[i]>=(double)_temperature.Value?Color.Firebrick:Color.FromArgb(35,50,67);
        }
        if(state.Coords is{Length:6} c)_coords.Text=$"SDK 좌표  X {c[0]:F1} / Y {c[1]:F1} / Z {c[2]:F1} mm\nRx {c[3]:F1} / Ry {c[4]:F1} / Rz {c[5]:F1}°";
        if(!_initializedTargets&&state.Angles is{Length:6})CopyCurrentTargets();
        if(state.Error is not null&&state.Error!=0)_progress.Text="로봇 오류 코드: "+state.Error;
        UpdateEnabled();
    }

    private void UpdateAngles(double[]? q)
    {
        if(q is not{Length:6})return;
        _state.Angles=q;
        for(var i=0;i<6;i++){
            if (!_editedTargets[i] && !_targets[i].ContainsFocus) SetTarget(i,q[i]);
            _actual[i].Text=q[i].ToString("F2");_actual[i].ForeColor=q[i]<(double)_targets[i].Minimum||q[i]>(double)_targets[i].Maximum?Color.Firebrick:Color.FromArgb(26,66,100);}
    }

    private async Task ActionAsync(Func<Task> action,bool interrupt=false)
    {
        if(_actions>0&&!interrupt){Log("다른 동작이 진행 중입니다. 중단하려면 STOP을 누르세요.");return;}
        _actions++;UpdateEnabled();
        try{await action();}
        catch(Exception exception)
        {
            Log("중단/오류: "+exception.Message);_progress.Text=exception.Message;
            if(!exception.Message.Contains("STOP")&&!_closing)MessageBox.Show(this,exception.Message,"명령 중단",MessageBoxButtons.OK,MessageBoxIcon.Warning);
        }
        finally{_actions--;UpdateEnabled();}
    }

    private void UpdateEnabled()
    {
        var idle=_actions==0&&!_closing;
        foreach(var control in _connectedControls)control.Enabled=_state.Connected&&idle;
        foreach(var control in _idleControls)control.Enabled=idle;
        _host.Enabled=_port.Enabled=_simulate.Enabled=idle&&!_state.Connected;
        _speed.Enabled=_tolerance.Enabled=_temperature.Enabled=_jointStep.Enabled=_xyzStep.Enabled=_gripValue.Enabled=_cycles.Enabled=idle;
        _bodyPose.Enabled=_bodyHeight.Enabled=_bodySpeed.Enabled=_bodyTolerance.Enabled=_state.Connected && idle && !_state.BodyLiftPending;
        _pickBody.Enabled=_state.Connected && idle && !_state.BodyLiftPending && _bodyPose.SelectedItem is PoseItem;
        _liftBody.Enabled=_state.Connected && idle && _state.BodyLiftPending;
        _stepGrid.Enabled=idle;_name.Enabled=idle;_sequencePose.Enabled=idle;
    }

    private async void ClosingAsync(object? sender,FormClosingEventArgs e)
    {
        if(_closed)return;e.Cancel=true;if(_closing)return;
        SaveSession();_closing=true;_timer.Stop();UpdateEnabled();_progress.Text="종료 전 정지 요청 중…";
        try{await _bridge.DisposeAsync();}catch(Exception exception){Log(exception.Message);}
        _closed=true;Close();
    }

    private void Ui(Action action)
    {
        if(IsDisposed||Disposing)return;
        if(InvokeRequired){try{BeginInvoke(action);}catch(InvalidOperationException){ }}else action();
    }
    private void Log(string text)
    {
        if(IsDisposed)return;
        if(_log.TextLength>70000)_log.Text=_log.Text[^40000..];
        _log.AppendText($"[{DateTime.Now:HH:mm:ss}] {text}{Environment.NewLine}");
    }
    private Button MotionButton(string text,string command,string name)
    {
        var button=Button(text,async()=>{var result=await _bridge.RequestAsync(command,Args());ApplyState(result);},name);_connectedControls.Add(button);return button;
    }
    private Button Button(string text,Func<Task> action,string name,bool interrupt=false)
    {
        var button=new Button{Text=text,Name=name,AutoSize=true,MinimumSize=new Size(65,30),Height=32,FlatStyle=FlatStyle.Flat,BackColor=Color.White,Margin=new Padding(3),Padding=new Padding(4,1,4,1)};
        button.FlatAppearance.BorderColor=Color.FromArgb(190,204,215);
        button.Click+=async(_,_)=>await ActionAsync(action,interrupt);return button;
    }
    private static NumericUpDown Number(decimal min,decimal max,decimal value,int width,int decimals=0)=>new(){Minimum=min,Maximum=max,Value=value,Width=width,DecimalPlaces=decimals,Increment=decimals>0?.1m:1m,ThousandsSeparator=false,Margin=new Padding(3,5,7,3)};
    private static Label Label(string text,bool bold=false)=>new(){Text=text,AutoSize=true,Margin=new Padding(4,7,5,5),Font=new Font("맑은 고딕",9,bold?FontStyle.Bold:FontStyle.Regular),ForeColor=Color.FromArgb(35,50,67)};
    private static Label Heading(string text)=>new(){Text=text,AutoSize=true,Font=new Font("맑은 고딕",10,FontStyle.Bold),Margin=new Padding(4,8,4,8),ForeColor=Color.FromArgb(24,63,94)};
    private static FlowLayoutPanel Flow()=>new(){Dock=DockStyle.Top,AutoSize=true,WrapContents=true,Margin=new Padding(0,2,0,3),Padding=new Padding(0)};
    private static FlowLayoutPanel Stack()=>new(){Dock=DockStyle.Fill,AutoSize=true,FlowDirection=FlowDirection.TopDown,WrapContents=false,Margin=new Padding(4),Padding=new Padding(2)};
    private static DataGridView Grid(string name)=>new(){Name=name,AutoGenerateColumns=false,AllowUserToAddRows=false,AllowUserToDeleteRows=false,RowHeadersVisible=false,MultiSelect=false,SelectionMode=DataGridViewSelectionMode.FullRowSelect,BackgroundColor=Color.White,BorderStyle=BorderStyle.FixedSingle,AutoSizeRowsMode=DataGridViewAutoSizeRowsMode.AllCells,ColumnHeadersHeightSizeMode=DataGridViewColumnHeadersHeightSizeMode.AutoSize};
}
