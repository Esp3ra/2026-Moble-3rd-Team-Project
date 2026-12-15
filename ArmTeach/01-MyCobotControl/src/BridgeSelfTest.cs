using System.Text.Json;

namespace MyCobotControl;

internal static class BridgeSelfTest
{
    internal static async Task<int> RunAsync(string? output)
    {
        var folder = Path.Combine(Path.GetTempPath(), "mycobot-control-selftest-" + Guid.NewGuid().ToString("N"));
        await using var bridge = new BridgeClient(folder);
        var passed = new List<string>();
        var report = new Dictionary<string, object?> { ["mode"] = "simulated_bridge_integration", ["data_directory"] = folder };
        try
        {
            var initial = await bridge.RequestAsync("read");
            if (initial.GetProperty("connected").GetBoolean()) throw new Exception("Startup unexpectedly connected");
            passed.Add("startup_has_no_robot_connection");
            var connected = await bridge.RequestAsync("connect", new { simulate = true });
            if (!connected.GetProperty("simulated").GetBoolean()) throw new Exception("Simulation flag missing");
            passed.Add("explicit_simulation_connection");
            var captured = await bridge.RequestAsync("capture", new { name = "테스트 위치" });
            var poseId = captured.GetProperty("id").GetString();
            var home = await bridge.RequestAsync("home", new { speed = 25 });
            var state = home.Deserialize<RobotState>(Wire.Json)!;
            if (state.Angles is null || state.Angles.Max(Math.Abs) > 2) throw new Exception("Home failed");
            await bridge.RequestAsync("move_pose", new { id = poseId, speed = 25 });
            passed.Add("capture_home_and_taught_pose_roundtrip");
            try
            {
                await bridge.RequestAsync("move_angles", new { angles = new[] { 999, 0, 0, 0, 0, 0 } });
                throw new Exception("Range rejection did not occur");
            }
            catch (InvalidOperationException exception) when (exception.Message.Contains("허용 범위")) { passed.Add("invalid_joint_target_rejected"); }
            var adjusted = await bridge.RequestAsync("jog", new {joint=1, delta=1});
            var adjustedQ = adjusted.Deserialize<RobotState>(Wire.Json)!.Angles!;
            if (Math.Abs(adjustedQ[0]+9)>.1) throw new Exception("Jog did not move measured J1");
            var together = await bridge.RequestAsync("move_angles", new {angles=new[]{-10,0,0,0,0,0},edited_joints=new[]{1}});
            if (together.Deserialize<RobotState>(Wire.Json)!.Angles![1]!=adjustedQ[1]) throw new Exception("Changed an unedited joint");
            passed.Add("jog_and_edited_axes_roundtrip");

            var pickPose = await bridge.RequestAsync("capture",new {name="몸통", purpose="body_pick"});
            var body = await bridge.RequestAsync("body_pick",new {id=pickPose.GetProperty("id").GetString(),speed=20,
                height_mm=20, contact_speed=6, position_tolerance_mm=1});
            if(!body.Deserialize<RobotState>(Wire.Json)!.BodyLiftPending) throw new Exception("Missing grasp confirmation state");
            var lifted = (await bridge.RequestAsync("body_lift",new {grasp_confirmed=true})).Deserialize<RobotState>(Wire.Json)!;
            if(lifted.BodyLiftPending || Math.Abs(lifted.Coords![2]-240)>1) throw new Exception("Lift did not finish");
            passed.Add("taught_body_pick_and_confirmed_lift");
            await bridge.RequestAsync("gripper",new {action="open"});
            var sequence = bridge.RequestAsync("sequence", new
            {
                speed = 25, cycles = 1,
                steps = new[] { new SequenceStep { Kind = "wait", Label = "STOP 대기", Value = 10 }, new SequenceStep { Kind = "close", Label = "실행되면 안 됨" } }
            });
            await Task.Delay(250);
            await bridge.RequestAsync("stop");
            try { await sequence; throw new Exception("Sequence ignored STOP"); }
            catch (InvalidOperationException exception) when (exception.Message.Contains("STOP")) { }
            var afterStop = await bridge.RequestAsync("read");
            if (afterStop.GetProperty("gripper").GetDouble() < 90) throw new Exception("A gripper command ran after STOP");
            passed.Add("stop_cancels_remaining_sequence_steps");
            var released = await bridge.RequestAsync("release");
            if (!released.GetProperty("torque").GetString()!.Contains("전송")) throw new Exception("Release command state not reported");
            passed.Add("release_reported_as_command_not_false_hardware_verification");
            report["passed"] = passed;
            report["completed"] = true;
            if (output is not null) await File.WriteAllTextAsync(output, JsonSerializer.Serialize(report, new JsonSerializerOptions { WriteIndented = true }));
            return 0;
        }
        catch (Exception exception)
        {
            report["passed"] = passed; report["completed"] = false; report["error"] = exception.ToString();
            if (output is not null) await File.WriteAllTextAsync(output, JsonSerializer.Serialize(report, new JsonSerializerOptions { WriteIndented = true }));
            return 1;
        }
    }
}
