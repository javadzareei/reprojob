# Regenerate from the repository root with VHS (https://github.com/charmbracelet/vhs):
#   vhs docs/demo/quickstart.tape
# It needs the tool installed (pip install reprojob) and writes docs/demo/quickstart.gif.
Output docs/demo/quickstart.gif

Set Shell "bash"
Set FontSize 15
Set Width 1280
Set Height 600
Set Padding 20
Set Framerate 12
Set TypingSpeed 35ms
Set Theme "Builtin Dark"

Hide
Type "export PS1='$ ' && clear"
Enter
Show

Hide
Type "OUT=$(mktemp -d) && clear"
Enter
Show
Type 'reprojob run smoke --jobs-dir examples/jobs --out "$OUT/smoke"'
Enter
Sleep 2s
Type "# What the manifest proves about that run"
Enter
Type `jq '{exit_code, stdout_matches_expected, inputs: .inputs.digests, results: [.results[] | {path, sha256}]}' "$OUT/smoke/manifest.json"`
Enter
Sleep 8s
