import os
import tempfile
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from automation import AutomationEngine
from data_loader import InspectionItem

LABEL = "Attach a photo of the expiration date here"
CARD = (
    '<div class="card" id="{id}"><h3>{title}</h3><div><span>*</span><p>' + LABEL + '</p></div>'
    '<input type="file" style="display:none" '
    'onchange="const i=document.createElement(\'img\');i.src=\'data:image/gif;base64,'
    'R0lGODlhAQABAAAAACw=\';i.style.cssText=\'width:40px;height:40px\';this.parentElement.appendChild(i)">'
    '<button onclick="this.previousElementSibling.click()">Add media</button>'
    '<button>Add note</button></div>'
)
PAGE = (
    "<main><h1>Yummi Sushi Opening Checklist</h1>"
    + CARD.format(id="ph7", title="Is the pH Buffer 7 Solution Expired?")
    + CARD.format(id="ph4", title="Is the pH Buffer =4 Solution Expired?")
    + "</main>"
)


def test_same_label_photo_rows_upload_to_their_own_card():
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        images = []
        for name in ("ph7_expiration.jpg", "ph4_expiration.jpg"):
            path = os.path.join(tmp, name)
            open(path, "wb").write(b"\xff\xd8\xff\xd9")
            images.append(path)
        browser = pw.chromium.launch()
        page = browser.new_page()
        page.set_content(PAGE)
        engine = AutomationEngine(account_name="test_profile")
        engine.page = page
        items = [
            InspectionItem("Calibration", LABEL, "", image_paths=[images[0]], image_required=True),
            InspectionItem("Calibration", LABEL, "", image_paths=[images[1]], image_required=True),
        ]
        with (
            patch("automation.time.sleep"),
            patch.object(engine, "_answer_question", return_value=True),
            patch.object(engine, "_require_inspection_page"),
            patch.object(engine, "_resolve_image_upload_question", side_effect=lambda q, _img: q),
        ):
            engine._fill_all_items(items)

        counts = page.evaluate("['ph7','ph4'].map(id => document.querySelectorAll('#' + id + ' img').length)")
        assert counts == [1, 1], (counts, engine.item_errors)
        assert not engine.item_errors
        assert page.evaluate("document.querySelectorAll('[data-cp-dup-hidden]').length") == 0
        assert page.locator("#ph7").is_visible()
        browser.close()
