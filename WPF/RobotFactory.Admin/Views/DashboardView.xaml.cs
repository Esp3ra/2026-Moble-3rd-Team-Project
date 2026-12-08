using System.ComponentModel;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using RobotFactory.Admin.ViewModels;
namespace RobotFactory.Admin.Views;
public partial class DashboardView:UserControl
{
 private Window? qrRoiWindow;
 private Window? inspectionPhotoWindow;
 private QrRoiViewModel? qrViewer;
 private DashboardViewModel? activeDashboard;
 public DashboardView()
 {
  InitializeComponent();
  Loaded += async (_, _) => await BindDashboardAsync(Model);
  Unloaded += (_, _) => DetachDashboard();
  DataContextChanged += async (_, e) =>
  {
   if (IsLoaded) await BindDashboardAsync(e.NewValue as DashboardViewModel);
  };
 }

 private async Task BindDashboardAsync(DashboardViewModel? dashboard)
 {
  if (ReferenceEquals(activeDashboard, dashboard)) return;
  DetachDashboard();
  if (dashboard is null) return;

  activeDashboard = dashboard;
  dashboard.PropertyChanged += DashboardPropertyChanged;
  dashboard.CameraTabVisible = CameraGrid.IsVisible;
  UpdateQrPreview();
  if (ReferenceEquals(activeDashboard, dashboard) && dashboard.HasSession)
   await dashboard.StartAsync();
 }

 private void DetachDashboard()
 {
  var dashboard = activeDashboard;
  activeDashboard = null;
  if (dashboard is not null) dashboard.PropertyChanged -= DashboardPropertyChanged;
  CloseDashboardWindows();
  NewPassword.Clear();
  dashboard?.Stop();
 }

 private void DashboardPropertyChanged(object? sender, PropertyChangedEventArgs e)
 {
  if (activeDashboard is not { } dashboard) return;
  if (e.PropertyName == nameof(DashboardViewModel.HasSession) && !dashboard.HasSession)
   DetachDashboard();
  else if (e.PropertyName == nameof(DashboardViewModel.CanOpenManagement) && !dashboard.CanOpenManagement)
   managementWindow?.Close();
 }

 private void CloseDashboardWindows()
 {
  inspectionPhotoWindow?.Close();
  managementWindow?.Close();
  historyWindow?.Close();
  qrRoiWindow?.Close();
  ReleaseQrViewer();
 }

 private void QrPreview_VisibilityChanged(object sender,DependencyPropertyChangedEventArgs e)=>UpdateQrPreview();
 private void CameraGrid_VisibilityChanged(object sender,DependencyPropertyChangedEventArgs e)
 {if(activeDashboard is {} model)model.CameraTabVisible=(bool)e.NewValue;}
 private void UpdateQrPreview()
 {
  if(activeDashboard is not { HasSession: true } dashboard)return;
  if(!QrPreview.IsVisible && qrRoiWindow is null){ReleaseQrViewer();return;}
  if(qrViewer is null && dashboard.CreateQrViewer() is { } viewer)
  {
   qrViewer = viewer;
   QrPreview.DataContext = viewer;
   viewer.Start();
  }
 }
 private void ReleaseQrViewer()
 {
  qrViewer?.Dispose();qrViewer=null;QrPreview.DataContext=null;
 }
 private void QrRoi_Click(object s,RoutedEventArgs e)
 {
  if (ActivatePanel(qrRoiWindow)) return;
  UpdateQrPreview();
  if(qrViewer is null)return;
  qrRoiWindow=new Window{Title="CAM 01 · 실시간 QR ROI",WindowState=WindowState.Maximized,WindowStartupLocation=WindowStartupLocation.CenterOwner,Owner=Window.GetWindow(this),Content=new QrRoiView{DataContext=qrViewer}};
  qrRoiWindow.ContentRendered+=MainWindow.FitFirstRestore;
  qrRoiWindow.Closed += (sender, _) =>
  {
   ((Window)sender!).Content = null;
   qrRoiWindow = null;
   UpdateQrPreview();
  };
  qrRoiWindow.Show();
 }
 private DashboardViewModel? Model=>DataContext as DashboardViewModel;
 private async void Reconcile_Click(object s,RoutedEventArgs e){if(Model is {} m)await m.ReconcileAsync();}
 private async void Image_Click(object sender, RoutedEventArgs e)
 {
  if (ActivatePanel(inspectionPhotoWindow) || Model is not { } model ||
      await model.InspectionImageAsync() is not { } photo ||
      !IsLoaded || !ReferenceEquals(activeDashboard, model) || !model.HasSession ||
      ActivatePanel(inspectionPhotoWindow)) return;
  var image = new Image { Source = photo.Image, Stretch = Stretch.Uniform, HorizontalAlignment = HorizontalAlignment.Center };
  var scroll = new ScrollViewer
  {
   Content = image, HorizontalScrollBarVisibility = ScrollBarVisibility.Auto,
   VerticalScrollBarVisibility = ScrollBarVisibility.Auto
  };
  var zoom = new Slider { Minimum = 0.5, Maximum = 4, Value = 1, Width = 150, VerticalAlignment = VerticalAlignment.Center };
  System.Windows.Automation.AutomationProperties.SetName(zoom, "사진 확대 비율");
  var zoomLabel = new TextBlock { Width = 50, Margin = new Thickness(8, 0, 0, 0), VerticalAlignment = VerticalAlignment.Center };
  var fitButton = new Button { Content = "화면 맞춤" };
  var controls = new StackPanel { Orientation = Orientation.Horizontal, Margin = new Thickness(0, 8, 0, 8) };
  controls.Children.Add(zoom);
  controls.Children.Add(zoomLabel);
  controls.Children.Add(fitButton);

  void UpdateImage()
  {
   if (scroll.ActualWidth <= 0 || scroll.ActualHeight <= 0) return;
   var fit = Math.Min(Math.Max(1, scroll.ActualWidth - 20) / photo.Image.PixelWidth,
       Math.Max(1, scroll.ActualHeight - 20) / photo.Image.PixelHeight);
   image.Width = photo.Image.PixelWidth * fit * zoom.Value;
   image.Height = photo.Image.PixelHeight * fit * zoom.Value;
   zoomLabel.Text = $"{zoom.Value:P0}";
  }

  fitButton.Click += (_, _) => { zoom.Value = 1; scroll.ScrollToTop(); scroll.ScrollToLeftEnd(); };
  zoom.ValueChanged += (_, _) => UpdateImage();
  scroll.SizeChanged += (_, _) => UpdateImage();
  var panel = new DockPanel { Margin = new Thickness(12) };
  var details = new TextBlock { Text = photo.Details, TextWrapping = TextWrapping.Wrap };
  DockPanel.SetDock(details, Dock.Top);
  DockPanel.SetDock(controls, Dock.Bottom);
  panel.Children.Add(details);
  panel.Children.Add(controls);
  panel.Children.Add(scroll);
  var window = new Window
  {
   Title = "보관 검사 사진", Width = 860, Height = 700, Owner = Window.GetWindow(this),
   WindowStartupLocation = WindowStartupLocation.CenterOwner, Content = panel
  };
  inspectionPhotoWindow = window;
  try { window.ShowDialog(); }
  finally
  {
   inspectionPhotoWindow = null;
   window.Content = null;
  }
 }

 private async void DeleteImage_Click(object sender, RoutedEventArgs e)
 {
  if (Model is not { } model || model.GetInspectionDeletionTarget() is not { } target) return;
  var prompt = $"보관 검사 사진을 삭제할까요?\n\n검사 ID {target.Inspection.InspectionId:D}\n보관 ID {target.ArchiveId:D}";
  if (MessageBox.Show(Window.GetWindow(this), prompt, "사진 삭제", MessageBoxButton.YesNo,
      MessageBoxImage.Warning, MessageBoxResult.No) == MessageBoxResult.Yes)
   await model.DeleteImageAsync(target);
 }
 private async void Accept_Click(object s,RoutedEventArgs e){if(Model is {} m)await m.AcceptAsync();}
 private async void Cancel_Click(object sender, RoutedEventArgs e)
 {
  if (Model is not { CanCancel: true, SelectedOrder: { } order } model) return;
  var prompt = $"이 주문을 취소하고 재고를 복구할까요?\n\n{order.Company}\n주문 ID {order.OrderId}";
  if (MessageBox.Show(Window.GetWindow(this), prompt, "주문 취소", MessageBoxButton.YesNo,
      MessageBoxImage.Question, MessageBoxResult.No) == MessageBoxResult.Yes && ReferenceEquals(activeDashboard, model))
   await model.CancelAsync(order.OrderId);
 }
 private async void ReadQr_Click(object s,RoutedEventArgs e){if(Model is {} m)await m.RetryQrAsync("READ_QR");}
 private async void SaveQr_Click(object s,RoutedEventArgs e){if(Model is {} m)await m.RetryQrAsync("SAVE_BINDING");}
 private async void More_Click(object s,RoutedEventArgs e){if(Model is {} m)await m.LoadMoreAsync();}
 private async void MoreHistory_Click(object s,RoutedEventArgs e)
 {
  if(Model is {} m)await m.LoadMoreHistoryAsync();
 }
 private void CopyHistoryIds_Click(object s,RoutedEventArgs e)
 {
  if(Model?.SelectedHistoryIds is not { Length: > 0 } ids)return;
  try { Clipboard.SetText(ids); }
  catch(System.Runtime.InteropServices.ExternalException)
  {
   MessageBox.Show(Window.GetWindow(this),"클립보드가 사용 중입니다. 잠시 후 다시 복사하세요.","이력 ID 복사");
  }
 }
 private async void Restock_Click(object sender, RoutedEventArgs e)
 {
  if (Model is not { } model || model.GetRestockEntry() is not { } entry) return;
  if (MessageBox.Show(Window.GetWindow(this), $"{entry.StockKey} 부품 {entry.Units}개를 입고할까요?",
      "재입고 확인", MessageBoxButton.YesNo, MessageBoxImage.Question, MessageBoxResult.No) == MessageBoxResult.Yes)
   await model.RestockAsync(entry);
 }

 private async void CreateAccount_Click(object sender, RoutedEventArgs e)
 {
  if (Model is not { } model) return;
  var password = NewPassword.Password;
  if (await model.CreateAccountAsync(password) && NewPassword.Password == password) NewPassword.Clear();
 }

 private async void MoreAccounts_Click(object sender, RoutedEventArgs e)
 {
  if (Model is { } model) await model.LoadMoreAccountsAsync();
 }

 private async void ChangeRole_Click(object sender, RoutedEventArgs e)
 {
  if (Model is not { } model || model.GetRoleChangeTarget() is not { } target) return;
  var prompt = $"{target.DisplayName} (ID {target.AccountId})\n{target.CurrentRole} → {target.NewRole}\n\n기존 세션이 종료되어 다시 로그인해야 합니다. 권한을 변경할까요?";
  if (MessageBox.Show(Window.GetWindow(this), prompt, "권한 변경 확인", MessageBoxButton.YesNo,
      MessageBoxImage.Warning, MessageBoxResult.No) == MessageBoxResult.Yes)
   await model.ChangeRoleAsync(target);
 }
}
