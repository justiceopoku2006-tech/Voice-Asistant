# Jay

Unzip this folder somewhere permanent and double-click `setup.bat`. You need Python 3.10 or newer, and internet for the first setup.

Say "Jay" and the command together ("Jay, open Notepad"), or say "Jay", wait for "Yes?", then speak.

| To do this | Say |
|---|---|
| Open | open Chrome / open my downloads / open the budget report / open github dot com |
| Close | close Notepad / close YouTube / close this window |
| Find files | find budget report, then "open number two" / what's in my documents |
| Programs | list installed programs / is VLC installed |
| Type | type hello comma how are you / start dictation ... stop dictation |
| Keys | press enter / press control s / scroll down / new tab / select all |
| Email | check my email / read email one / emails from Ama |
| Web | search for ... / go to bbc dot com / play ... on YouTube / who is ... |
| Read aloud | read this page / read everything / read the selection. **Escape** stops Jay talking |
| Power | shut down / restart / lock my laptop / cancel |
| Mode | go offline / go online / automatic mode |
| Jay | stop listening / quit |

While dictating you can also say comma, full stop, question mark and new line.

Reading a page works by copying its text. Jay puts back text you had copied, but not a copied picture or file.

## Start and uninstall
- `start.bat` starts Jay again after you quit it.
- `uninstall.bat` removes Jay. Quit Jay first, and delete this folder afterwards.

## Settings
Right-click the tray icon and choose **Open settings file**, then restart Jay after saving.

- `speech_language`: try `en-GH` or `en-GB` if online recognition mishears you.
- `wake_words`: if Jay misses its name, add what it hears instead. If it wakes by accident, remove `"j"`.
- `microphone`: a number from `.venv\Scripts\python jay.py --list-mics`.
- `search_folders`: limit file search, for example `["D:\\Work"]`.

## Later changes
Run these in this folder:

    .venv\Scripts\python jay.py --text             type commands to test without a mic
    .venv\Scripts\python jay.py --setup-email      connect or change email
    .venv\Scripts\python jay.py --install-startup  start with Windows
    .venv\Scripts\python jay.py --remove-startup   stop starting with Windows
