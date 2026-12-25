# SiOS Games End-to-End

Say *"I wanna run Cyberpunk"* (or *"je veux jouer à le Witcher 3"*, *"play 0 A.D."*, *"CP2077"*) and SiOS handles the entire pipeline:
- **Zero preinstalled game stores:** Steam, Heroic (GOG/Epic), and Lutris (Battle.net/EA/Ubisoft) are never bundled in SiOS; only the store you actually need is installed on demand via signed recipes.
- **Ask once, remember forever:** If a game is on multiple stores, SiOS asks once where you own it and remembers. You always sign into the store directly (SiOS never sees passwords).
- **Honest limits:** Kernel anti-cheat games (e.g. VALORANT) are honestly refused with Linux alternatives; weak hardware suggests Ultra-Low + FSR/DLSS or GeForce NOW; offline requests are queued cleanly.
- **Auto crash fallback & clean uninstall:** If a launch recipe crashes, SiOS tries the next Proton/overlay recipe automatically and remembers what worked. Uninstalling a game removes its store client only when no other game uses it.
- **CLI:** `sios games prepare <title>`, `sios games play <title>`, `sios games library`, `sios games uninstall <title>`.
