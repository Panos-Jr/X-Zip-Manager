pyinstaller --noconfirm --onedir --windowed --add-data "sites.json;." --add-data "game_parse.py;." --exclude-module PyQt6 --exclude-module PySide6 --name="X-Zip Manager" xzip_manager.py

pause