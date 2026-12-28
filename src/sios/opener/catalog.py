"""Small curated knowledge for opening things: native apps per file kind,
Linux equivalents for well-known apps, and web versions."""

from __future__ import annotations

# File kind -> desktop-file ids / commands that can open it natively, best first.
NATIVE_HANDLERS: dict[str, list[str]] = {
    "text": ["org.xfce.mousepad", "gedit", "kate", "libreoffice-writer", "xdg-editor"],
    "pdf": ["org.gnome.Evince", "okular", "xpdf", "libreoffice-draw", "google-chrome", "firefox-esr"],
    "office": ["libreoffice-writer", "libreoffice-calc", "libreoffice-impress", "onlyoffice-desktopeditors"],
    "image": ["org.xfce.ristretto", "eog", "gwenview", "libreoffice-draw", "google-chrome"],
    "audio": ["vlc", "mpv", "rhythmbox"],
    "video": ["vlc", "mpv", "totem"],
    "archive": ["org.gnome.FileRoller", "xarchiver", "ark"],
    "folder": ["thunar", "nautilus", "dolphin", "pcmanfm"],
    "web_link": ["google-chrome", "firefox-esr", "chromium"],
}

# Command names to look for on PATH, best first.
NATIVE_COMMANDS: dict[str, list[str]] = {
    "text": ["mousepad", "gedit", "kate", "libreoffice"],
    "pdf": ["evince", "okular", "xpdf", "libreoffice", "google-chrome"],
    "office": ["libreoffice"],
    "image": ["ristretto", "eog", "gwenview", "libreoffice"],
    "audio": ["vlc", "mpv"],
    "video": ["vlc", "mpv"],
    "archive": ["file-roller", "xarchiver", "ark"],
    "folder": ["thunar", "nautilus", "dolphin"],
    "web_link": ["google-chrome", "firefox", "chromium"],
}

# File kind -> trusted native package that adds a handler (official distro repo).
KIND_PACKAGES: dict[str, str] = {
    "text": "mousepad",
    "pdf": "evince",
    "office": "libreoffice",
    "image": "ristretto",
    "audio": "vlc",
    "video": "vlc",
    "archive": "file-roller",
}

# Headless checks: the file is readable by a native command-line tool.
HEADLESS_CHECKS: dict[str, list[str]] = {
    "pdf": ["pdftotext"],
    "text": [],
    "archive": ["unzip"],
}

# App name -> (native Linux package or None, friendly alternative name, web version or None)
EQUIVALENTS: dict[str, tuple[str | None, str, str | None]] = {
    "photoshop": ("gimp", "GIMP", "https://www.photopea.com"),
    "adobe photoshop": ("gimp", "GIMP", "https://www.photopea.com"),
    "illustrator": ("inkscape", "Inkscape", None),
    "lightroom": ("darktable", "darktable", None),
    "notepad++": (None, "a native text editor", None),
    "notepad": (None, "a native text editor", None),
    "microsoft office": ("libreoffice", "LibreOffice", "https://www.office.com"),
    "office": ("libreoffice", "LibreOffice", "https://www.office.com"),
    "ms office": ("libreoffice", "LibreOffice", "https://www.office.com"),
    "word": ("libreoffice", "LibreOffice Writer", "https://www.office.com"),
    "microsoft word": ("libreoffice", "LibreOffice Writer", "https://www.office.com"),
    "excel": ("libreoffice", "LibreOffice Calc", "https://www.office.com"),
    "microsoft excel": ("libreoffice", "LibreOffice Calc", "https://www.office.com"),
    "powerpoint": ("libreoffice", "LibreOffice Impress", "https://www.office.com"),
    "outlook": ("thunderbird", "Thunderbird", "https://outlook.live.com"),
    "itunes": ("rhythmbox", "Rhythmbox", "https://music.apple.com"),
    "safari": ("firefox-esr", "Firefox", None),
    "internet explorer": ("firefox-esr", "Firefox", None),
    "winrar": ("file-roller", "the Archive Manager (with 7-Zip support)", None),
    "7-zip": ("p7zip-full", "7-Zip for Linux", None),
    "7zip": ("p7zip-full", "7-Zip for Linux", None),
    "putty": ("putty", "PuTTY for Linux", None),
    "visual studio": ("code", "Visual Studio Code", "https://vscode.dev"),
    "premiere": ("kdenlive", "Kdenlive", None),
    "final cut": ("kdenlive", "Kdenlive", None),
    "final cut pro": ("kdenlive", "Kdenlive", None),
    "skype": (None, "Skype on the web", "https://web.skype.com"),
    "autocad": ("librecad", "LibreCAD", "https://web.autocad.com"),
    "matlab": ("octave", "GNU Octave", "https://matlab.mathworks.com"),
}

# Apps known to have a native Linux build in the distro repo.
NATIVE_APPS: dict[str, str] = {
    "vlc": "vlc", "vlc media player": "vlc",
    "gimp": "gimp",
    "firefox": "firefox-esr", "mozilla firefox": "firefox-esr", "firefox-esr": "firefox-esr",
    "chrome": "chromium", "chromium": "chromium",
    "libreoffice": "libreoffice",
    "inkscape": "inkscape",
    "blender": "blender",
    "audacity": "audacity",
    "thunderbird": "thunderbird",
    "krita": "krita",
    "obs": "obs-studio", "obs studio": "obs-studio", "obs-studio": "obs-studio",
    "putty": "putty",
    "filezilla": "filezilla",
    "kdenlive": "kdenlive",
    "telegram": "telegram-desktop",
    "vscode": "code", "vs code": "code", "visual studio code": "code", "code": "code", "vscodium": "codium",
    "steam": "steam-installer", "steam-installer": "steam-installer",
    "evince": "evince", "document viewer": "evince", "document viewer (pdf)": "evince", "document viewer pdf": "evince", "pdf viewer": "evince",
}

# Popular Mac apps and the closest thing on Linux.
MAC_ALTERNATIVES: dict[str, str] = {
    "pages": "LibreOffice Writer",
    "numbers": "LibreOffice Calc",
    "keynote": "LibreOffice Impress",
    "sketch": "Inkscape",
    "pixelmator": "GIMP",
}


# --- ADR 0039: Hardened Open-Anything format & decision-ladder additions ---

NATIVE_HANDLERS.update({
    "font": ["org.gnome.font-viewer", "font-manager"],
    "ebook": ["com.github.johnfactotum.Foliate", "calibre-ebook-viewer", "okular"],
    "cad_3d": ["blender", "freecad", "meshlab"],
    "raw_photo": ["darktable", "rawtherapee", "gimp"],
    "design_image": ["gimp", "krita"],
    "torrent": ["transmission-gtk", "qbittorrent"],
    "calendar_contact": ["thunderbird", "org.gnome.Calendar", "org.gnome.Contacts"],
    "subtitle": ["org.xfce.mousepad", "subtitleeditor", "aegisub"],
    "disk_image": ["gnome-disk-image-mounter", "org.gnome.DiskUtility"],
})

NATIVE_COMMANDS.update({
    "font": ["gnome-font-viewer", "font-manager"],
    "ebook": ["foliate", "ebook-viewer", "okular"],
    "cad_3d": ["blender", "freecad", "meshlab"],
    "raw_photo": ["darktable", "rawtherapee", "gimp"],
    "design_image": ["gimp", "krita"],
    "torrent": ["transmission-gtk", "qbittorrent"],
    "calendar_contact": ["thunderbird", "gnome-calendar"],
    "subtitle": ["mousepad", "subtitleeditor", "gedit"],
    "disk_image": ["gnome-disks"],
})

KIND_PACKAGES.update({
    "font": "gnome-font-viewer",
    "ebook": "foliate",
    "cad_3d": "blender",
    "raw_photo": "darktable",
    "design_image": "gimp",
    "torrent": "transmission-gtk",
    "calendar_contact": "thunderbird",
    "subtitle": "mousepad",
    "disk_image": "gnome-disk-utility",
})

# Apps available natively via Flatpak (Flathub ID) when not in apt
FLATPAK_APPS: dict[str, str] = {
    "discord": "com.discordapp.Discord",
    "spotify": "com.spotify.Client",
    "slack": "com.slack.Slack",
    "obsidian": "md.obsidian.Obsidian",
    "steam": "com.valvesoftware.Steam",
    "zoom": "us.zoom.Zoom",
    "bitwarden": "com.bitwarden.desktop",
    "keepassxc": "org.keepassxc.KeePassXC",
    "vlc": "org.videolan.VLC",
    "vlc media player": "org.videolan.VLC",
    "gimp": "org.gimp.GIMP",
    "blender": "org.blender.Blender",
    "obs": "com.obsproject.Studio",
    "obs studio": "com.obsproject.Studio",
    "kdenlive": "org.kde.kdenlive",
    "libreoffice": "org.libreoffice.LibreOffice",
    "vscode": "com.visualstudio.code",
    "vs code": "com.visualstudio.code",
    "visual studio code": "com.visualstudio.code",
    "audacity": "org.audacityteam.Audacity",
    "firefox": "org.mozilla.firefox",
    "evince": "org.gnome.Evince",
    "document viewer": "org.gnome.Evince",
    "document viewer (pdf)": "org.gnome.Evince",
    "document viewer pdf": "org.gnome.Evince",
    "pdf viewer": "org.gnome.Evince",
    "telegram": "org.telegram.desktop",
    "signal": "org.signal.Signal",
}

# Official web apps (rung 2 of the program decision ladder)
WEB_APPS: dict[str, tuple[str, str]] = {
    "figma": ("Figma Web", "https://www.figma.com"),
    "notion": ("Notion Web", "https://www.notion.so"),
    "canva": ("Canva Web", "https://www.canva.com"),
    "photoshop": ("Photopea (Photoshop-compatible web editor)", "https://www.photopea.com"),
    "slack": ("Slack Web", "https://app.slack.com"),
    "discord": ("Discord Web", "https://discord.com/app"),
    "spotify": ("Spotify Web Player", "https://open.spotify.com"),
    "microsoft office": ("Office on the Web", "https://www.office.com"),
    "word": ("Word on the Web", "https://www.office.com"),
    "excel": ("Excel on the Web", "https://www.office.com"),
    "whatsapp": ("WhatsApp Web", "https://web.whatsapp.com"),
    "telegram": ("Telegram Web", "https://web.telegram.org"),
    "zoom": ("Zoom Web", "https://app.zoom.us/wc"),
    "google docs": ("Google Docs", "https://docs.google.com"),
    "gmail": ("Gmail", "https://mail.google.com"),
    "trello": ("Trello Web", "https://trello.com"),
}

# Known Windows game keywords/titles that prefer Proton over plain Wine
PROTON_GAMES: set[str] = {
    "steam", "epic", "cyberpunk", "elden ring", "gta", "witcher", "skyrim",
    "counter-strike", "dota", "baldur", "hades", "stardew", "minecraft",
    "factorio", "terraria", "hollow knight", "valorant", "doom", "fallout",
}

# Known-good per-app Wine recipes (auto winetricks + DXVK hints)
KNOWN_GOOD_WINE_RECIPES: dict[str, dict[str, object]] = {
    "notepad++": {"winetricks": ["corefonts"], "dxvk": False},
    "foobar2000": {"winetricks": ["corefonts"], "dxvk": False},
    "irfanview": {"winetricks": ["corefonts"], "dxvk": False},
    "rufus": {"winetricks": [], "dxvk": False, "native_note": "Use SiOS USB Maker / gnome-disks natively on Linux instead."},
    "paint.net": {"winetricks": ["dotnet48", "corefonts"], "dxvk": True},
    "mp3tag": {"winetricks": ["vcrun2019", "corefonts"], "dxvk": False},
    "heidisql": {"winetricks": ["corefonts"], "dxvk": False},
}

MAC_ALTERNATIVES.update({
    "finder": "Files (Thunar / Nautilus)",
    "preview": "Evince / Ristretto",
    "garageband": "LMMS / Ardour",
    "logic pro": "Ardour / Reaper",
    "xcode": "VS Code + GCC/Clang",
    "iterm2": "GNOME Terminal / Kitty",
    "transmit": "FileZilla",
    "alfred": "SiOS Goal Bar / Ulauncher",
})
