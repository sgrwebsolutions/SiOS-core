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
    "vlc": "vlc", "gimp": "gimp", "firefox": "firefox-esr", "chrome": "chromium", "chromium": "chromium",
    "libreoffice": "libreoffice", "inkscape": "inkscape", "blender": "blender", "audacity": "audacity",
    "thunderbird": "thunderbird", "krita": "krita", "obs": "obs-studio", "putty": "putty",
    "filezilla": "filezilla", "kdenlive": "kdenlive", "telegram": "telegram-desktop",
}

# Popular Mac apps and the closest thing on Linux.
MAC_ALTERNATIVES: dict[str, str] = {
    "pages": "LibreOffice Writer",
    "numbers": "LibreOffice Calc",
    "keynote": "LibreOffice Impress",
    "sketch": "Inkscape",
    "pixelmator": "GIMP",
}
