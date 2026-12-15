namespace MyCobotControl;

internal static class Program
{
    [STAThread]
    private static void Main(string[] args)
    {
        ApplicationConfiguration.Initialize();
        Application.SetUnhandledExceptionMode(UnhandledExceptionMode.CatchException);
        Application.ThreadException += (_, e) => MessageBox.Show(e.Exception.Message, "MyCobot 제어", MessageBoxButtons.OK, MessageBoxIcon.Error);
        if (args.Contains("--self-test"))
        {
            var output = args.SkipWhile(x => x != "--self-test").Skip(1).FirstOrDefault();
            var code = BridgeSelfTest.RunAsync(output).GetAwaiter().GetResult();
            Environment.ExitCode = code;
            return;
        }
        Application.Run(new MainForm(args.Contains("--simulate")));
    }
}
