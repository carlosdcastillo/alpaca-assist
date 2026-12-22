import base64
from unittest.mock import Mock

from webview_api import WebViewAPI


def test_one_dialog_returns_valid_images_in_order_and_reports_skips(tmp_path):
    first = tmp_path / "first.PNG"
    first.write_bytes(b"\x89PNG\r\n\x1a\nfirst")
    bad = tmp_path / "broken.jpg"
    bad.write_bytes(b"not an image")
    last = tmp_path / "last.gif"
    last.write_bytes(b"GIF89alast")
    window = Mock()
    window.create_file_dialog.return_value = [str(p) for p in (first, bad, last)]
    api = WebViewAPI(Mock())
    api.set_window(window)

    result = api.attach_image()

    window.create_file_dialog.assert_called_once()
    assert window.create_file_dialog.call_args.kwargs["allow_multiple"] is True
    assert result["success"]
    assert bad.name in result["error"]
    assert result["images"] == [
        {
            "filename": path.name,
            "mime_type": mime,
            "data": base64.b64encode(path.read_bytes()).decode(),
        }
        for path, mime in [(first, "image/png"), (last, "image/gif")]
    ]
