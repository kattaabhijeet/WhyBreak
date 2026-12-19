# VHS tape script to regenerate docs/demo.gif (https://github.com/charmbracelet/vhs)
Output docs/demo.gif

Set Shell "bash"
Set FontSize 14
Set Width 960
Set Height 540
Set Theme "Catppuccin Mocha"

Hide
Type "DEMO_REPO=$(python docs/setup_demo_repo.py)"
Enter
Sleep 1s
Type 'cd "$DEMO_REPO" && clear'
Enter
Sleep 500ms
Show

Type "whybreak --test test_payment_flow --top 2"
Enter
Sleep 2s
Type "whybreak --error 'ZeroDivisionError in billing/invoice.py:3' --top 2"
Enter
Sleep 3s

Hide
Type 'cd - >/dev/null && rm -rf "$DEMO_REPO"'
Enter
