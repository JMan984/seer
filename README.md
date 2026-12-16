# seer

Live screen describer for blind and low-vision gamers, Windows 10/11, no admin needed.

Seer watches a screen region (your game window, or the OBS preview showing a console capture), sends frames to an AI vision brain, and speaks plain spatial descriptions out loud: surroundings, glass, paths, hazards, items, on-screen text. Descriptions run 2-3 short sentences with direction, every few seconds, and also appear as big subtitles for deaf or hard-of-hearing players. Game volume ducks while it speaks.

Details and the download: https://seer.jm4n.xyz

## Features

- Element toggles: surroundings, glass, paths/doors, hazards, items, on-screen text. The narration prompt builds itself from your ticks.
- Seer filter: a floating always-on-top window showing a high-contrast version of the feed (edges lit, background dimmed).
- Speak-on-change: identical frames are skipped, so no chatter and no wasted calls. Describe-now forces a description.
- Subtitles: big white-on-black text at the bottom of the screen.
- Voice picker + speed slider: any Windows voice, speed 100-400.
- Duck game volume while Seer speaks, then it comes back.
- Region picker: drag a box over the area to watch instead of editing settings.json.
- Hold-tilde rapid mode: describes every second while you sweep a room (double-tap tilde locks it on).
- Ctrl+tilde replays the last description.
- Profiles: save interval + toggles per game, swap from the dropdown.

## Hotkeys

- Tilde ` : start/stop describing (works while the game has focus)
- Double-tap tilde : lock rapid mode on, no holding needed. A single tap stops and clears the lock.
- Ctrl+tilde : repeat the last description
- Both are changeable in settings.json ("hotkey", "repeat_hotkey")

## Install from source

Requires Python 3.11+ on Windows.

    python -m pip install -r requirements.txt
    python seer.py

Or build a standalone exe:

    build.bat

that produces dist\seer.exe (PyInstaller, onefile, no console).

## Brains and privacy

Seer calls an AI vision model to describe frames. Default is Groq (qwen 3.8 27b, free tier, fast); Cloudflare Workers AI (llama 3.2 11b vision) is the slower fallback. API keys are entered in the app and stay on your PC in settings.json; nothing is sent anywhere except the vision call itself. Everything else works offline.

Third-party dependencies (see requirements.txt) are all under permissive licenses: MIT (mss, keyboard, pycaw, comtypes), Apache-2.0 (requests), MPL-2.0 (pyttsx3), and Pillow's permissive HPND license.

## Honest testing status

Tested: still-frame descriptions via the default brain, and clean install/uninstall of the packaged build.

Not yet tested: fast-action or high-motion scenes, live end-to-end over a real game, installation with a screen reader, and use by real blind or low-vision players.

## License

MIT.
