using System.ComponentModel;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using RobotFactory.Admin.ViewModels;

namespace RobotFactory.Admin.Views;

/// <summary>A session-owned snapshot, with no camera or photo polling of its own.</summary>
public sealed class InspectionPhotoWindow : Window
{
    public InspectionPhotoWindow(ArchivedInspectionPhoto photo, DashboardViewModel model)
    {
        Title = "보관 검사 사진";
        Width = 860;
        Height = 700;
        WindowStartupLocation = WindowStartupLocation.CenterOwner;
        var image = new Image { Source = photo.Image, Stretch = Stretch.Uniform,
            HorizontalAlignment = HorizontalAlignment.Center, Name = "InspectionPhotoImage" };
        var scroll = new ScrollViewer { Content = image,
            HorizontalScrollBarVisibility = ScrollBarVisibility.Auto, VerticalScrollBarVisibility = ScrollBarVisibility.Auto };
        var zoom = new Slider { Minimum = .5, Maximum = 4, Value = 1, Width = 150,
            VerticalAlignment = VerticalAlignment.Center, Name = "InspectionPhotoZoom" };
        System.Windows.Automation.AutomationProperties.SetName(zoom, "사진 확대 비율");
        var zoomLabel = new TextBlock { Width = 50, Margin = new Thickness(8, 0, 0, 0), VerticalAlignment = VerticalAlignment.Center };
        var fitButton = new Button { Content = "화면 맞춤" };
        fitButton.SetResourceReference(StyleProperty, "PrimaryButton");
        var controls = new StackPanel { Orientation = Orientation.Horizontal, Margin = new Thickness(0, 8, 0, 8) };
        controls.Children.Add(zoom);
        controls.Children.Add(zoomLabel);
        controls.Children.Add(fitButton);
        var details = new TextBlock { Text = photo.Details, TextWrapping = TextWrapping.Wrap, FontSize = 12 };
        details.SetResourceReference(ForegroundProperty, "Muted");
        var title = new TextBlock
        {
            Text = "보관 검사 사진", FontWeight = FontWeights.SemiBold, FontSize = 17,
            Margin = new Thickness(0, 0, 0, 4)
        };
        var inspectionInfo = new StackPanel();
        inspectionInfo.Children.Add(title);
        inspectionInfo.Children.Add(details);
        var header = new Border { Child = inspectionInfo, Padding = new Thickness(12, 8, 12, 8), Margin = new Thickness(0, 0, 0, 8) };
        header.SetResourceReference(StyleProperty, "Card");
        header.SetResourceReference(Border.BackgroundProperty, "PanelHeader");
        header.SetResourceReference(Border.BorderBrushProperty, "PanelHeaderEdge");
        var imageCard = new Border { Child = scroll, Padding = new Thickness(0) };
        imageCard.SetResourceReference(StyleProperty, "Card");

        SetResourceReference(BackgroundProperty, "Canvas");
        SetResourceReference(ForegroundProperty, "Ink");
        var panel = new DockPanel { Margin = new Thickness(12) };
        DockPanel.SetDock(header, Dock.Top);
        DockPanel.SetDock(controls, Dock.Bottom);
        panel.Children.Add(header);
        panel.Children.Add(controls);
        panel.Children.Add(imageCard);
        Content = panel;

        void UpdateImage()
        {
            if (scroll.ActualWidth <= 0 || scroll.ActualHeight <= 0) return;
            var fit = Math.Min(Math.Max(1, scroll.ActualWidth - 20) / photo.Image.PixelWidth,
                Math.Max(1, scroll.ActualHeight - 20) / photo.Image.PixelHeight);
            image.Width = photo.Image.PixelWidth * fit * zoom.Value;
            image.Height = photo.Image.PixelHeight * fit * zoom.Value;
            zoomLabel.Text = $"{zoom.Value:P0}";
        }
        fitButton.Click += (_, _) => { zoom.Value = 1; UpdateImage(); scroll.ScrollToTop(); scroll.ScrollToLeftEnd(); };
        zoom.ValueChanged += (_, _) => UpdateImage();
        scroll.SizeChanged += (_, _) => UpdateImage();
        var closed = false;
        void EndSession()
        {
            if (!Dispatcher.CheckAccess()) { Dispatcher.BeginInvoke(new Action(EndSession)); return; }
            if (!closed) Close();
        }
        void SessionChanged(object? sender, PropertyChangedEventArgs args)
        {
            if (string.IsNullOrWhiteSpace(model.AdminToken)) EndSession();
        }
        model.SessionExpired += EndSession;
        model.PropertyChanged += SessionChanged;
        Loaded += (_, _) =>
        {
            if (!model.IsCurrentInspectionPhoto(photo)) EndSession();
            else UpdateImage();
        };
        Closed += (_, _) =>
        {
            closed = true;
            model.SessionExpired -= EndSession;
            model.PropertyChanged -= SessionChanged;
            image.Source = null;
            details.Text = "";
            Content = null;
        };
    }
}
