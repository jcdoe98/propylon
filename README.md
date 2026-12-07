# Propylon

The small server behind the Apple TV game ports ([Silt Strider](https://github.com/jcdoe98/openmw-tvos) for
Morrowind, and Arx Fatalis): it keeps each game's saves, hands out the player's own game files and Morrowind mods, and
announces itself on the network by Bonjour so the TV app finds it without an address. Python 3 standard library only:
runs on a Mac or a Raspberry Pi (Linux needs `avahi-utils` for Bonjour).

```sh
python3 propylon.py [--root ~/GameSaves] [--data ~/GameData] [--port 8737]
```

- `~/GameSaves/<game>/`: saves, as plain folders (old versions kept in `.versions`).
- `~/GameData/<game>/`: the player's own game files, read only (e.g. their Morrowind folder in `GameData/openmw`,
  mods in `GameData/openmw/Mods`, one folder per mod).
- `http://<this machine>:8737/`: a setup page with what each game needs and when an Apple TV last came by.

`com.jcdoe98.propylon.plist` is a macOS LaunchAgent that keeps it running (edit the paths).
The full HTTP interface is described at the top of `propylon.py`.

Formerly called savehub.
