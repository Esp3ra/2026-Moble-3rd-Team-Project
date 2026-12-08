using System.Windows;
using System.Windows.Controls;

namespace RobotFactory.Admin.Views;

public partial class DashboardView
{
    private Window? managementWindow;
    private Window? historyWindow;

    // Move the existing controls, rather than constructing a second model or
    // duplicating business handlers. Both windows share the live dashboard model.
    public void ShowManagementWindow()
    {
        if (Model?.CanOpenManagement != true) return;
        if (managementWindow is not null) { managementWindow.Activate(); return; }
        managementWindow = OpenPanel(ManagementHost, "관리자 기능 · 검사 / 재고 / 계정 / 현장 확인 / 결산", 1180, 820);
        managementWindow.Closed += (_, _) => managementWindow = null;
        managementWindow.Show();
    }

    private void OrderHistory_Click(object sender, RoutedEventArgs e)
    {
        if (Model is null) return;
        if (historyWindow is not null) { historyWindow.Activate(); return; }
        historyWindow = OpenPanel(HistoryHost, "선택 주문 상세·이력", 1200, 700);
        historyWindow.Closed += (_, _) => historyWindow = null;
        historyWindow.Show();
    }

    private Window OpenPanel(Border host, string title, double width, double height)
    {
        var content = host.Child;
        host.Child = null;
        var window = new Window
        {
            Title = title, Owner = Window.GetWindow(this), DataContext = DataContext,
            Width = Math.Min(width, SystemParameters.WorkArea.Width * .9),
            Height = Math.Min(height, SystemParameters.WorkArea.Height * .9),
            MinWidth = 640, MinHeight = 420,
            WindowStartupLocation = WindowStartupLocation.CenterOwner,
            Content = new Border { Padding = new Thickness(14), Child = content }
        };
        // Closing an inspection photo must not leave a protected image visible
        // after logout: DashboardView.Unloaded closes all owned panels.
        window.Closed += (_, _) =>
        {
            if (window.Content is Border surface) surface.Child = null;
            window.Content = null;
            host.Child = content;
        };
        return window;
    }
}
