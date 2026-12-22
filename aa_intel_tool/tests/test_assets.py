"""Verify the bundled assets on both generations of django-sri."""

# Standard Library
from base64 import b64encode
from hashlib import sha512
from pathlib import Path

# Django
from django.contrib.staticfiles import finders
from django.template.loader import render_to_string
from django.test import SimpleTestCase, override_settings


@override_settings(
    STATIC_URL="/assets/",
    STORAGES={
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        }
    },
)
class TestIntelAssets(SimpleTestCase):
    """Render the templates against the installed static file and SRI APIs."""

    @override_settings(USE_SRI=True, SRI_ALGORITHM="sha512")
    def test_stylesheet_and_script_have_matching_integrity(self):
        for bundle, asset, tag in (
            ("css", "css/aa-intel-tool.min.css", '<link rel="stylesheet" href="{}"{}>'),
            ("js", "javascript/aa-intel-tool.min.js", '<script src="{}"{}></script>'),
        ):
            with self.subTest(bundle=bundle):
                path = f"aa_intel_tool/{asset}"
                data = Path(finders.find(path)).read_bytes()
                digest = b64encode(sha512(data).digest()).decode()
                attrs = f' crossorigin="anonymous" integrity="sha512-{digest}"'
                html = render_to_string(
                    f"aa_intel_tool/bundles/aa-intel-tool-{bundle}.html"
                )
                self.assertHTMLEqual(html, tag.format(f"/assets/{path}", attrs))

    @override_settings(DEBUG=False, USE_SRI=False)
    def test_disabling_integrity_preserves_script_url(self):
        self.assertHTMLEqual(
            render_to_string("aa_intel_tool/bundles/aa-intel-tool-js.html"),
            '<script src="/assets/aa_intel_tool/javascript/aa-intel-tool.min.js"></script>',
        )
