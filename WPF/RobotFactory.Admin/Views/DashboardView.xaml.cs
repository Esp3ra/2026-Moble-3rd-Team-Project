using System.ComponentModel;
using System.Windows;
using System.Windows.Controls;
using RobotFactory.Admin.ViewModels;
namespace RobotFactory.Admin.Views;
public partial class DashboardView:UserControl
{
 private InspectionPhotoWindow? inspectionPhotoWindow;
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
  ReleaseQrViewer();
 }

 private void QrPreview_VisibilityChanged(object sender,DependencyPropertyChangedEventArgs e)=>UpdateQrPreview();
 private void CameraGrid_VisibilityChanged(object sender,DependencyPropertyChangedEventArgs e)
 {if(activeDashboard is {} model)model.CameraTabVisible=(bool)e.NewValue;}
 private void UpdateQrPreview()
 {
  if(activeDashboard is not { HasSession: true } dashboard)return;
  if(!QrPreview.IsVisible){ReleaseQrViewer();return;}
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
 private DashboardViewModel? Model=>DataContext as DashboardViewModel;
 private async void Image_Click(object sender, RoutedEventArgs e)
 {
  if (ActivatePanel(inspectionPhotoWindow) || activeDashboard is not { HasSession: true } model ||
      await model.InspectionImageAsync() is not { } photo ||
      !IsLoaded || !ReferenceEquals(activeDashboard, model) || !model.IsCurrentInspectionPhoto(photo) ||
      ActivatePanel(inspectionPhotoWindow)) return;
  var window = new InspectionPhotoWindow(photo, model) { Owner = Window.GetWindow(this) };
  inspectionPhotoWindow = window;
  window.Closed += (_, _) => inspectionPhotoWindow = null;
  window.ShowDialog();
 }

 private async void StartProcess_Click(object sender, RoutedEventArgs e)
 {
  if (Model is { } model)
   await model.PlantActionAsync("START");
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
 private async void RetryQrFailure_Click(object sender, RoutedEventArgs e)
 {
  if (Model is not {} model) return;
  if (model.CanSaveQr) await model.RetryQrAsync("SAVE_BINDING");
  else if (model.CanReadQr) await model.RetryQrAsync("READ_QR");
 }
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

 private async void RegisterPalletReturn_Click(object sender,RoutedEventArgs e)
 {
  if(Model is not {} model || model.GetPalletReturnEntry() is not {} entry)return;
  if(MessageBox.Show(Window.GetWindow(this),$"{entry.PalletId}\n종료 회차 {entry.ReturnCycleId}\n\n실제 회수·재적재한 팔레트를 사용 가능으로 등록할까요?","팔레트 회수 확인",MessageBoxButton.YesNo,MessageBoxImage.Question,MessageBoxResult.No)==MessageBoxResult.Yes)
   await model.RegisterPalletReturnAsync(entry);
 }
 private async void CheckPalletReturn_Click(object sender,RoutedEventArgs e)
 {
  if(Model is {} model)await model.CheckPalletReturnAsync();
 }
 private async void RefreshPalletReturnContext_Click(object sender,RoutedEventArgs e)
 {
  if(Model is {} model)await model.RefreshPalletReturnContextAsync();
 }

}
