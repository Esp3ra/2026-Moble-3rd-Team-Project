using System.Windows;
using System.Windows.Controls;
using RobotFactory.Admin.ViewModels;
namespace RobotFactory.Admin.Views;
public partial class DashboardView:UserControl
{
 private Window? qrRoiWindow;
 private QrRoiViewModel? qrViewer;
 public DashboardView()
 {
  InitializeComponent();
  Loaded+=async(_,_)=>{UpdateQrPreview();if(Model is {} m){m.CameraTabVisible=CameraGrid.IsVisible;await m.StartAsync();}};
  Unloaded+=(_,_)=>{managementWindow?.Close();historyWindow?.Close();qrRoiWindow?.Close();ReleaseQrViewer();NewPassword.Clear();Model?.Stop();};
 }
 private void QrPreview_VisibilityChanged(object sender,DependencyPropertyChangedEventArgs e)=>UpdateQrPreview();
 private void CameraGrid_VisibilityChanged(object sender,DependencyPropertyChangedEventArgs e)
 {if(Model is {} model)model.CameraTabVisible=(bool)e.NewValue;}
 private void UpdateQrPreview()
 {
  if(!IsLoaded || QrPreview is null)return;
  if(!QrPreview.IsVisible && qrRoiWindow is null){ReleaseQrViewer();return;}
  if(qrViewer is null && Model is {} model)
  {
   qrViewer=new QrRoiViewModel(new Uri(model.ServerAddress),model.AdminToken,model.ReportSessionExpired,canConfigure:model.IsSuperAdmin);
   QrPreview.DataContext=qrViewer;
   qrViewer.Start();
  }
 }
 private void ReleaseQrViewer()
 {
  qrViewer?.Dispose();qrViewer=null;QrPreview.DataContext=null;
 }
 private void QrRoi_Click(object s,RoutedEventArgs e)
 {
  if(qrRoiWindow is not null){qrRoiWindow.Activate();return;}
  UpdateQrPreview();
  if(qrViewer is null)return;
  qrRoiWindow=new Window{Title="CAM 01 · 실시간 QR ROI",WindowState=WindowState.Maximized,WindowStartupLocation=WindowStartupLocation.CenterOwner,Owner=Window.GetWindow(this),Content=new QrRoiView{DataContext=qrViewer}};
  qrRoiWindow.ContentRendered+=MainWindow.FitFirstRestore;
  qrRoiWindow.Closed+=(_,_)=>{qrRoiWindow=null;UpdateQrPreview();};qrRoiWindow.Show();
 }
 private DashboardViewModel? Model=>DataContext as DashboardViewModel;
 private async void Reconcile_Click(object s,RoutedEventArgs e){if(Model is {} m)await m.ReconcileAsync();}
 private async void Image_Click(object sender, RoutedEventArgs e)
 {
  if (Model is not { } model || await model.InspectionImageAsync() is not { } photo ||
      !IsLoaded || !ReferenceEquals(Model, model) || !model.IsCurrentInspectionPhoto(photo)) return;
  var window = new InspectionPhotoWindow(photo, model) { Owner = Window.GetWindow(this) };
  void ClosePhoto(object _, RoutedEventArgs __) => window.Close();
  Unloaded += ClosePhoto;
  try { window.ShowDialog(); }
  finally { Unloaded -= ClosePhoto; }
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
 private async void Cancel_Click(object s,RoutedEventArgs e){if(Model is {} m && MessageBox.Show(Window.GetWindow(this),"선택 주문을 취소하고 재고를 복구할까요?","주문 취소",MessageBoxButton.YesNo)==MessageBoxResult.Yes)await m.CancelAsync();}
 private async void Start_Click(object s,RoutedEventArgs e){if(Model is {} m)await m.PlantActionAsync("START");}
 private async void Pause_Click(object s,RoutedEventArgs e){if(Model is {} m)await m.PlantActionAsync("PAUSE");}
 private async void Resume_Click(object s,RoutedEventArgs e){if(Model is {} m)await m.PlantActionAsync("RESUME");}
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
