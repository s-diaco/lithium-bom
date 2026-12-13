import json
import re
import tempfile
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.test import Client, SimpleTestCase, override_settings
from django.urls import reverse

from bom.storage import NonStrictManifestStaticFilesStorage


class TestManifestStaticFiles(SimpleTestCase):
    def test_collectstatic_hashes_assets_and_rewrites_font_urls(self):
        with tempfile.TemporaryDirectory() as tmp:
            storages = {
                **settings.STORAGES,
                "staticfiles": {
                    "BACKEND": "bom.storage.NonStrictManifestStaticFilesStorage",
                },
            }
            with override_settings(STATIC_ROOT=tmp, STORAGES=storages):
                call_command("collectstatic", interactive=False, clear=True, verbosity=0)

                manifest_path = Path(tmp) / "staticfiles.json"
                self.assertTrue(manifest_path.is_file())
                paths = json.loads(manifest_path.read_text(encoding="utf-8"))["paths"]

                app_css = paths["bom/css/app.css"]
                mi_css = paths["bom/css/material-icons.css"]
                ui_js = paths["bom/js/bom-ui.js"]
                icon_font = paths[
                    "bom/font/MaterialSymbolsRounded[FILL,GRAD,opsz,wght].woff2"
                ]

                self.assertRegex(app_css, r"^bom/css/app\.[0-9a-f]{12}\.css$")
                self.assertRegex(mi_css, r"^bom/css/material-icons\.[0-9a-f]{12}\.css$")
                self.assertRegex(ui_js, r"^bom/js/bom-ui\.[0-9a-f]{12}\.js$")
                self.assertRegex(
                    icon_font,
                    r"^bom/font/MaterialSymbolsRounded\[FILL,GRAD,opsz,wght\]\.[0-9a-f]{12}\.woff2$",
                )

                # Preload in base.html and @font-face in material-icons.css must share the hashed font.
                mi_text = (Path(tmp) / mi_css).read_text(encoding="utf-8")
                self.assertIn(Path(icon_font).name, mi_text)

                # Legacy missing static path does not raise ValueError (manifest_strict=False).
                storage = NonStrictManifestStaticFilesStorage(location=tmp)
                self.assertEqual(
                    storage.url("bom/doc/test_bom_5_intelligent.csv"),
                    "/static/bom/doc/test_bom_5_intelligent.csv",
                )

                # Reload storage from the newly written manifest before rendering.
                from django.core.files.storage import storages as django_storages

                django_storages._storages.pop("staticfiles", None)

                # Rendered page emits hashed CSS links.
                response = Client().get(reverse("login"))
                self.assertEqual(response.status_code, 200)
                html = response.content.decode("utf-8")
                self.assertIn(f"/static/{app_css}", html)
                self.assertIn(f"/static/{mi_css}", html)

    def test_caddyfile_caches_hashed_immutable_and_revalidates_unhashed(self):
        caddyfile = Path("Caddyfile").read_text(encoding="utf-8")
        self.assertRegex(caddyfile, r"@hashed\s+path_regexp\s+\\\.\[0-9a-f\]\{12\}\\\.")
        self.assertIn('header @hashed Cache-Control "public, max-age=31536000, immutable"', caddyfile)
        self.assertIn('header @unhashed Cache-Control "public, no-cache"', caddyfile)
        self.assertNotIn("max-age=86400", caddyfile)
