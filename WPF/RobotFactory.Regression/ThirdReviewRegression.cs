using System.Net.Http;
using RobotFactory.Admin.Services;
using RobotFactory.Admin.ViewModels;

static partial class Program
{
    static async Task RunThirdReviewFixes()
    {
        foreach (var (reasons, label) in new (List<string>, string)[]
        {
            (["QR_MISMATCH"], "QR 불일치"),
            (["WRONG_PART"], "부품 불일치"),
            (["WRONG_PART", "QR_MISMATCH"], "QR·부품 불일치"),
            ([], "불일치")
        })
        {
            using var wire = new LiveInspectionWire { CustomVerdict = "MISMATCH", CustomReasons = reasons };
            using var http = new HttpClient(wire);
            var model = new DashboardViewModel(new FactoryApiClient(http)) { AdminToken = "test-only", CameraTabVisible = false };
            try
            {
                await model.StartAsync();
                Check(model.CycleBadges[2].Status == label, "live mismatch uses its actual reasons: " + label);
                wire.FailInspection = true;
                await model.RefreshAsync();
                Check(model.HeaderWarning.Contains("‘" + label + "’") && model.CycleBadges[2].Status == "조회 실패",
                    "last known mismatch retains the correct cause during a read failure");

                var target = new InspectionSelection(Guid.NewGuid(), Guid.NewGuid(), Guid.NewGuid());
                Check(new InspectionChoice(target, DateTimeOffset.Now, "", "INSPECTION_MISMATCH", null).VerdictLabel == "불일치",
                    "history without detail metadata uses a neutral mismatch label");
                Check(new InspectionChoice(target, DateTimeOffset.Now, "", "INSPECTION_MISMATCH", 1, "MISMATCH", reasons).VerdictLabel == label,
                    "history and live verdict labels agree");
            }
            finally { model.Stop(); }

            using var historyWire = new ManagementWire { LatestVerdict = "MISMATCH", LatestReasons = reasons };
            using var historyHttp = new HttpClient(historyWire);
            var historyModel = new DashboardViewModel(new FactoryApiClient(historyHttp))
                { AdminToken = "test-only", OrderState = "전체", CameraTabVisible = false };
            try
            {
                await historyModel.StartAsync();
                Check(historyModel.SelectedInspectionChoice?.VerdictLabel == label &&
                    historyModel.Inspection?.InspectionId == historyWire.Second.ToString(),
                    "the actual selected history row uses that inspection response's mismatch reasons");
            }
            finally { historyModel.Stop(); }
        }

        using (var wire = new LiveInspectionWire { ReworkHold = true })
        using (var http = new HttpClient(wire))
        {
            var model = new DashboardViewModel(new FactoryApiClient(http)) { AdminToken = "test-only", CameraTabVisible = false };
            try
            {
                await model.StartAsync();
                Check(model.HeaderWarning.Contains("검사 QR을 읽지"), "first attempt shows its matching hold reason");
                wire.SecondAttempt = true;
                wire.FailInspection = true;
                await model.RefreshAsync();
                Check(model.HeaderSummary == "검사 결과 조회 실패" && !model.HeaderWarning.Contains("검사 QR을 읽지"),
                    "failed second detail read cannot display the first attempt's hold reason");
                wire.FailInspection = false;
                await model.RefreshAsync();
                Check(model.CycleBadges[2].Status == "부품 누락" && !model.HeaderWarning.Contains("검사 QR을 읽지"),
                    "second attempt without a hold reason clears the old first reason");
                wire.SecondAttempt = false;
                wire.ReworkPending = true;
                await model.RefreshAsync();
                Check(model.HeaderSummary == "재검사 대기" && !model.HeaderWarning.Contains("검사 QR을 읽지"),
                    "rework boundary takes priority over old hold records");
                wire.SecondAttempt = true;
                wire.HoldSecondInspection = true;
                await model.RefreshAsync();
                Check(model.HeaderWarning.Contains("검사 QR을 읽지") && wire.LastInspection == wire.SecondFailed,
                    "a matching second attempt reason is shown after its detail succeeds");
            }
            finally { model.Stop(); }
        }

        using (var wire = new ManagementWire { TimeoutFirstMetadata = true })
        using (var http = new HttpClient(wire))
        {
            var model = new DashboardViewModel(new FactoryApiClient(http)) { AdminToken = "test-only", OrderState = "전체", CameraTabVisible = false };
            try
            {
                await model.StartAsync();
                Check(model.InspectionStatus == "" && model.Inspection?.AttemptNumber == 2 &&
                    model.SelectedInspectionChoice?.VerdictLabel == "합격" &&
                    model.InspectionChoices.Single(row => row.Target.InspectionId == wire.First).Label == "검사 기록",
                    "an older metadata timeout preserves the selected second result");
            }
            finally { model.Stop(); }
        }

        using (var wire = new ManagementWire { HoldFirstMetadata = new(TaskCreationOptions.RunContinuationsAsynchronously) })
        using (var http = new HttpClient(wire))
        {
            var model = new DashboardViewModel(new FactoryApiClient(http)) { AdminToken = "test-only", OrderState = "전체", CameraTabVisible = false };
            var start = model.StartAsync();
            await Until(() => wire.MetadataWaiting);
            model.ClearSession();
            await start;
            Check(model.Inspection is null && model.InspectionChoices.Count == 0 && model.AdminToken == "",
                "actual session cancellation still discards inspection results and metadata");
        }
    }
}
