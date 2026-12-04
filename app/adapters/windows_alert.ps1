# PowerShell/WPF script for MES urgent desktop alert (FR-10, MES-D241).
# Shows a topmost, non-modal window with "Close" button.
# Parameters via command line: -EventId -Category -Message

# Parametres from Python adapter
$eventId = $args[0]  # string
$category  = $args[1]  # string
$message   = $args[2]  # string

# Load WPF assembly
if (-not [System.Reflection.Assembly]::LoadWithPartialName("PresentationFramework")) {
    exit 1
}

# Create the window
$window = New-Object System.Windows.Window
$window.Title       = "MES — срочное уведомление"
$window.Topmost     = $true
$window.ShowActivated = $false
$window.ShowInTaskbar = $true
$window.WindowStartupLocation = "CenterScreen"
$window.ResizeMode = "NoResize"
$window.Width     = 460
$window.SizeToContent = "Height"

# Text blocks
$textBlock = New-Object System.Windows.Controls.TextBlock
$textBlock.Text   = $message
$textBlock.WordWrapping = $true
$textBlock.Margin = New-Object System.Windows.Thickness(10)

# Event ID label
$eventLabel = New-Object System.Windows.Controls.TextBlock
$eventLabel.Text = "ID события: $eventId"
$eventLabel.Margin = New-Object System.Windows.Thickness(10, 10, 10, 0)

# Category label
$catLabel = New-Object System.Windows.Controls.TextBlock
$catLabel.Text = "Категория: $category"
$catLabel.Margin = New-Object System.Windows.Thickness(10, 0, 10, 0)

# Close button
$button = New-Object System.Windows.Controls.Button
$button.Content = "Закрыть"
$button.Width = 80
$button.Height = 30
$button.Margin = New-Object System.Windows.Thickness(10, 0, 10, 10)
$button.Add_Click({ $window.Close() })

# Layout
$stackPanel = New-Object System.Windows.Controls.StackPanel
$stackPanel.Children.Add($textBlock)
$stackPanel.Children.Add($eventLabel)
$stackPanel.Children.Add($catLabel)
$stackPanel.Children.Add($button)

$window.Content = $stackPanel

# Show the window (non-modal, stays open until closed)
$window.Show()

# Keep the process alive until the window is closed.
# Application.Run processes the message loop.
$app = New-Object System.Windows.Application
$app.Run($window)

# When Application.Run returns, the window is closed — exit PowerShell.
exit 0