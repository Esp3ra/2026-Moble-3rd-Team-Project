using System.Windows.Controls;
using System.Windows;
using Microsoft.Win32;
using RobotFactory.Admin.ViewModels;

namespace RobotFactory.Admin.Views;

public partial class SettlementView : UserControl
{
    public SettlementView() => InitializeComponent();
    private async void Query_Click(object sender,RoutedEventArgs e){if(DataContext is SettlementViewModel m)await m.QueryAsync();}
    private void Period_Click(object sender,RoutedEventArgs e){if(DataContext is SettlementViewModel m && sender is Button {Tag:string period})m.SetPeriod(period);}
    private async void Save_Click(object sender,RoutedEventArgs e)
    {
        if(DataContext is not SettlementViewModel {CanSave:true} m)return;
        var dialog=new SaveFileDialog {Title="공정 실적 PDF 저장",Filter="PDF 문서 (*.pdf)|*.pdf",DefaultExt=".pdf",AddExtension=true,
            OverwritePrompt=true,CheckPathExists=true,FileName=$"MOBOT_공정실적_{m.From:yyyyMMdd}_{m.To:yyyyMMdd}.pdf"};
        if(dialog.ShowDialog(Window.GetWindow(this))==true)await m.SaveAsync(dialog.FileName,overwriteConfirmed:System.IO.File.Exists(dialog.FileName));
    }
}
