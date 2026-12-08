"""
Config cho CLIENT – chạy trên máy client (meeting_gui_client).
Mặc định kết nối server cục bộ ("127.0.0.1"), có thể ghi đè qua biến môi trường
HPH_SERVER_HOST hoặc nhập trực tiếp Server IP trên màn hình đăng nhập.
"""
import os

# Địa chỉ IP của server:
# - Mặc định: "127.0.0.1" (chạy cùng máy với server)
# - Có thể đặt biến môi trường HPH_SERVER_HOST hoặc sửa trên Login UI khi chạy LAN/VPN
SERVER_HOST = os.environ.get("HPH_SERVER_HOST", "127.0.0.1")

TCP_PORT = 8888
UDP_PORT_VOICE = 9999
UDP_PORT_VIDEO = 10000

UDP_PORT = UDP_PORT_VOICE

GATEWAY_PORT = 8765
WS_PORT = GATEWAY_PORT

APP_NAME = "HPH Meeting – Client"
