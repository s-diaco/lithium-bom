import re
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import translation
from djmoney.money import Money

from unittest.mock import patch

from bom.forms import (
    CustomerPriceLoadForm,
    _resolve_customer_for_organization,
)

from bom.helpers import (
    create_a_fake_customer,
    create_a_fake_customer_price,
    create_a_fake_part_revision,
    create_a_fake_seller_part,
    create_some_fake_parts,
    create_some_fake_sellers,
    create_user_and_organization,
)
from bom.models import Customer, CustomerPrice, Organization, Part, User
from bom.utils import (
    apply_profit,
    attach_current_profit_percents,
    customer_price_adjusted_base,
    customer_price_current_base,
    customer_price_preview_context,
    customer_price_profit_tiers,
    implied_profit_percent,
)


@override_settings(BOM_CONFIG=settings.BOM_CONFIG_DEFAULT)
class TestCustomerPricingHelpers(TransactionTestCase):
    def test_apply_profit_markup_and_rounding(self):
        price = apply_profit(Decimal("100"), Decimal("20"), currency="USD")
        self.assertEqual(price, Money(120, "USD"))

        # IRR quantizes to whole units (no fractional rial).
        price = apply_profit(Decimal("100"), Decimal("12.5"), currency="IRR")
        self.assertEqual(price, Money(113, "IRR"))

        price = apply_profit(Money(10, "USD"), Decimal("0"))
        self.assertEqual(price, Money(10, "USD"))

    def test_implied_profit_percent(self):
        self.assertEqual(
            implied_profit_percent(Decimal("100"), Decimal("120")),
            Decimal("20.00"),
        )
        self.assertIsNone(implied_profit_percent(Decimal("0"), Decimal("10")))
        self.assertIsNone(implied_profit_percent(None, Decimal("10")))

    def test_customer_price_profit_tiers_use_bom_overhead_base(self):
        tiers = customer_price_profit_tiers(
            Decimal("100"), currency="USD"
        )
        adjusted = customer_price_adjusted_base(Decimal("100"), currency="USD")
        self.assertEqual(adjusted, Money(100, "USD"))
        self.assertEqual(
            [t["profit_percent"] for t in tiers],
            [
                Decimal("15"),
                Decimal("20"),
                Decimal("25"),
                Decimal("30"),
                Decimal("35"),
                Decimal("40"),
                Decimal("45"),
            ],
        )
        tier_20 = next(t for t in tiers if t["profit_percent"] == Decimal("20"))
        self.assertEqual(
            tier_20["price"],
            apply_profit(adjusted, Decimal("20"), currency="USD"),
        )
        tier_45 = next(t for t in tiers if t["profit_percent"] == Decimal("45"))
        self.assertEqual(
            tier_45["price"],
            apply_profit(adjusted, Decimal("45"), currency="USD"),
        )

    def test_format_datetime_helper(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from django.utils import timezone

        from bom.constants import CALENDAR_GREGORIAN, CALENDAR_JALALI
        from bom.datetime_format import format_datetime

        self.assertEqual(format_datetime(None), "-")

        tehran = ZoneInfo("Asia/Tehran")
        dt = datetime(2026, 8, 23, 12, 30, tzinfo=tehran)
        with timezone.override("Asia/Tehran"):
            self.assertEqual(
                format_datetime(dt, calendar=CALENDAR_JALALI),
                "1405/6/1, 12:30",
            )
            self.assertEqual(
                format_datetime(dt, calendar=CALENDAR_GREGORIAN),
                "2026/8/23, 12:30",
            )

    def test_format_date_helper(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from django.utils import timezone

        from bom.constants import CALENDAR_GREGORIAN, CALENDAR_JALALI
        from bom.datetime_format import format_date

        self.assertEqual(format_date(None), "-")

        tehran = ZoneInfo("Asia/Tehran")
        dt = datetime(2026, 8, 23, 12, 30, tzinfo=tehran)
        with timezone.override("Asia/Tehran"):
            self.assertEqual(
                format_date(dt, calendar=CALENDAR_JALALI),
                "1405/6/1",
            )
            self.assertEqual(
                format_date(dt, calendar=CALENDAR_GREGORIAN),
                "2026/8/23",
            )


@override_settings(BOM_CONFIG=settings.BOM_CONFIG_DEFAULT)
class TestCustomerPricing(TransactionTestCase):
    def setUp(self):
        self.client = Client()
        self.user, self.organization = create_user_and_organization()
        self.profile = self.user.bom_profile(organization=self.organization)
        self.profile.role = "A"
        self.profile.save()
        self.client.login(username="kasper", password="ghostpassword")
        translation.activate("en-US")
        self.parts = create_some_fake_parts(self.organization)
        self.part = self.parts[0]
        # Ensure a known non-zero unit cost for pricing tests.
        from bom.models import SellerPart

        SellerPart.objects.filter(manufacturer_part__part=self.part).delete()
        sellers = create_some_fake_sellers(self.organization)
        mp = self.part.manufacturer_parts().first()
        create_a_fake_seller_part(
            sellers[0],
            mp,
            1,
            1,
            Money(100, self.organization.currency),
            5,
            Money(0, self.organization.currency),
        )
        part_revision = self.part.latest()
        part_revision.material = "no_bom"
        part_revision.save()
        self.customer = create_a_fake_customer(
            self.organization, name="Buyer One"
        )

    def _tier_price(self, base_cost, profit_percent):
        adjusted = customer_price_adjusted_base(
            base_cost, currency=self.organization.currency
        )
        return apply_profit(
            adjusted, profit_percent, currency=self.organization.currency
        )

    def _confirm_payload(
        self,
        profit_percent,
        price_amount,
        reference_price=None,
        note="",
        quantity=1,
    ):
        reference = (
            price_amount if reference_price is None else reference_price
        )
        return {
            "action": "confirm",
            "part": self.part.id,
            "profit_percent": str(profit_percent),
            "price": str(price_amount),
            "reference_price": str(reference),
            "quantity": str(quantity),
            "note": note,
        }

    def test_customer_price_create_derived(self):
        part_revision = self.part.latest()
        base_cost = part_revision.bom_unit_cost_at_quantity(1)
        self.assertIsNotNone(base_cost)
        tier_price = self._tier_price(base_cost, Decimal("20"))

        response = self.client.post(
            reverse(
                "bom:customer-price-create", kwargs={"customer_id": self.customer.id}
            ),
            self._confirm_payload(
                Decimal("20"), tier_price.amount, note="auto"
            ),
        )
        self.assertEqual(response.status_code, 302)
        row = CustomerPrice.objects.get(customer=self.customer, part=self.part)
        self.assertEqual(row.quantity, 1)
        self.assertFalse(row.is_manual_price)
        self.assertEqual(row.profit_percent, Decimal("20.00"))
        self.assertEqual(row.price, tier_price)
        self.assertEqual(row.base_cost, base_cost)

    def test_customer_price_create_manual_back_computes_percent(self):
        part_revision = self.part.latest()
        base_cost = part_revision.bom_unit_cost_at_quantity(1)
        tier_price = self._tier_price(base_cost, Decimal("20"))
        manual_price = tier_price.amount + 1

        response = self.client.post(
            reverse(
                "bom:customer-price-create", kwargs={"customer_id": self.customer.id}
            ),
            self._confirm_payload(
                Decimal("20"),
                manual_price,
                reference_price=tier_price.amount,
                note="manual",
            ),
        )
        if response.status_code != 302:
            form = response.context.get("confirm_form")
            self.fail(
                f"Expected redirect, got {response.status_code}: "
                f"{getattr(form, 'errors', None)}"
            )
        row = CustomerPrice.objects.get(customer=self.customer, part=self.part)
        self.assertEqual(row.quantity, 1)
        self.assertTrue(row.is_manual_price)
        self.assertEqual(
            row.profit_percent,
            implied_profit_percent(base_cost, manual_price),
        )

    def test_latest_prices_returns_newest_per_part(self):
        older = create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("10")
        )
        newer = create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("30")
        )
        latest = list(self.customer.latest_prices())
        self.assertEqual(len(latest), 1)
        self.assertEqual(latest[0].id, newer.id)
        self.assertEqual(self.part.latest_customer_price(self.customer).id, newer.id)
        self.assertNotEqual(older.id, newer.id)

    def test_price_history_excludes_current_prices(self):
        oldest = create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("10")
        )
        middle = create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("20")
        )
        newest = create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("30")
        )
        history = list(self.customer.price_history())
        self.assertEqual([row.id for row in history], [middle.id, oldest.id])
        self.assertNotIn(newest.id, [row.id for row in history])

        response = self.client.get(
            reverse("bom:customer-info", kwargs={"customer_id": self.customer.id})
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [row.id for row in response.context["latest_prices"]],
            [newest.id],
        )
        self.assertEqual(
            [row.id for row in response.context["price_history"]],
            [middle.id, oldest.id],
        )

    def test_price_history_omits_manual_column(self):
        create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("10")
        )
        create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("30")
        )
        response = self.client.get(
            reverse("bom:customer-info", kwargs={"customer_id": self.customer.id})
        )
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        history_idx = html.find("Price history")
        if history_idx < 0:
            history_idx = html.find("تاریخچه قیمت")
        self.assertGreater(history_idx, -1)
        history_html = html[history_idx:]
        self.assertNotRegex(history_html, r">\s*(Manual|دستی)\s*<")
        self.assertRegex(history_html, r">\s*(Created|ایجاد شده)\s*<")
        self.assertRegex(history_html, r">\s*(By|توسط)\s*<")

    def test_bom_unit_cost_varies_with_quantity_via_seller_selection(self):
        from bom.models import SellerPart

        sellers = create_some_fake_sellers(self.organization)
        mp = self.part.manufacturer_parts().first()
        SellerPart.objects.filter(manufacturer_part__part=self.part).delete()
        create_a_fake_seller_part(
            sellers[0],
            mp,
            1,
            1,
            Money(100, self.organization.currency),
            5,
            Money(0, self.organization.currency),
        )
        create_a_fake_seller_part(
            sellers[1],
            mp,
            5000,
            1,
            Money(40, self.organization.currency),
            5,
            Money(0, self.organization.currency),
        )
        part_revision = self.part.latest()
        part_revision.material = "no_bom"
        part_revision.save()

        unit_cost = part_revision.bom_unit_cost_at_quantity(1)
        high_qty_cost = part_revision.bom_unit_cost_at_quantity(10000)
        self.assertIsNotNone(unit_cost)
        self.assertIsNotNone(high_qty_cost)
        self.assertNotEqual(unit_cost.amount, high_qty_cost.amount)

    def test_cross_org_isolation(self):
        other_user = User.objects.create_user(
            "other", "other@example.com", "otherpassword"
        )
        other_org = Organization.objects.create(
            name="Other Org",
            subscription="P",
            owner=other_user,
        )
        other_customer = create_a_fake_customer(other_org, name="Other Buyer")

        response = self.client.get(
            reverse("bom:customer-info", kwargs={"customer_id": other_customer.id})
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("bom:customers"))

    def test_viewer_cannot_delete_customer(self):
        self.profile.role = "V"
        self.profile.save()
        response = self.client.get(
            reverse("bom:customer-delete", kwargs={"customer_id": self.customer.id}),
            HTTP_REFERER=reverse("bom:customers"),
        )
        self.assertIn(response.status_code, (302, 307))
        self.assertTrue(Customer.objects.filter(pk=self.customer.id).exists())

    def test_viewer_cannot_view_customer_prices(self):
        row = create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("20")
        )
        self.profile.role = "V"
        self.profile.save(update_fields=["role"])
        referer = reverse("bom:materials")

        response = self.client.get(
            reverse("bom:customers"), HTTP_REFERER=referer
        )
        self.assertIn(response.status_code, (302, 307, 403))

        response = self.client.get(
            reverse("bom:customer-info", kwargs={"customer_id": self.customer.id}),
            HTTP_REFERER=referer,
        )
        self.assertIn(response.status_code, (302, 307, 403))

        response = self.client.get(
            reverse(
                "bom:customer-export-prices",
                kwargs={"customer_id": self.customer.id},
            )
            + "?format=csv",
            HTTP_REFERER=referer,
        )
        self.assertIn(response.status_code, (302, 307, 403))

        response = self.client.get(
            reverse(
                "bom:part-customer-price-create",
                kwargs={"part_id": self.part.id},
            ),
            HTTP_REFERER=referer,
        )
        self.assertIn(response.status_code, (302, 307, 403))

        response = self.client.get(
            reverse(
                "bom:part-customer-price-create-for-customer",
                kwargs={
                    "part_id": self.part.id,
                    "customer_id": self.customer.id,
                },
            ),
            HTTP_REFERER=referer,
        )
        self.assertIn(response.status_code, (302, 307, 403))

        response = self.client.get(
            reverse(
                "bom:customer-price-edit", kwargs={"customer_price_id": row.id}
            ),
            HTTP_REFERER=referer,
        )
        self.assertIn(response.status_code, (302, 307, 403))

        response = self.client.get(
            reverse(
                "bom:customer-price-delete",
                kwargs={"customer_price_id": row.id},
            ),
            HTTP_REFERER=referer,
        )
        self.assertIn(response.status_code, (302, 307, 403))
        self.assertTrue(CustomerPrice.objects.filter(pk=row.id).exists())

        response = self.client.get(
            reverse("bom:part-info", kwargs={"part_id": self.part.id})
        )
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertNotIn('id="customers-tab"', html)
        self.assertNotIn('id="customers"', html)
        self.assertNotIn(str(row.price.amount), html)
        self.assertEqual(list(response.context["customer_prices"]), [])

        response = self.client.get(reverse("bom:home"))
        self.assertEqual(response.status_code, 200)
        home_html = response.content.decode()
        self.assertNotIn(reverse("bom:customers"), home_html)

        response = self.client.get(reverse("bom:materials"))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(reverse("bom:customers"), response.content.decode())

    def test_customer_price_load_form_part_autocomplete_avoids_verbose_str(self):
        """Material picker on customer-info must not call verbose_str()/BOM cost."""
        form = CustomerPriceLoadForm(
            organization=self.organization, customer=self.customer
        )
        with self.assertNumQueries(0), patch.object(
            Part, "verbose_str", side_effect=AssertionError("BOM label path")
        ), patch.object(Part, "latest", side_effect=AssertionError("Revision lookup")):
            html = str(form["part"])
        self.assertIn(reverse("bom:part-number-suggest"), html)
        self.assertNotIn(self.part.full_part_number(), html)
        self.assertNotIn("JSON.parse", html)

    def test_admin_can_view_customer_prices(self):
        row = create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("20")
        )

        response = self.client.get(reverse("bom:customers"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.customer.name)

        response = self.client.get(
            reverse("bom:customer-info", kwargs={"customer_id": self.customer.id})
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.customer.name)
        # Amount-only in cells; currency lives in the two-row header.
        from bom.templatetags.bom_i18n import money_amount

        self.assertContains(response, money_amount(row.price))
        # Copy icon next to customer price (hidden in print).
        self.assertContains(response, "bom-copy-amount")
        self.assertContains(response, "content_copy")
        self.assertContains(response, 'data-copy="%s"' % money_amount(row.price).replace(",", ""))
        self.assertRegex(
            response.content.decode(),
            r'class="bom-copy-amount printer-hide"',
        )

        response = self.client.get(
            reverse(
                "bom:customer-export-prices",
                kwargs={"customer_id": self.customer.id},
            )
            + "?format=csv"
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(self.part.full_part_number(), response.content.decode())

        response = self.client.get(
            reverse("bom:part-info", kwargs={"part_id": self.part.id})
        )
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('id="customers-tab"', html)
        self.assertIn('id="customers"', html)
        self.assertContains(response, self.customer.name)
        self.assertIn("bom-copy-amount", html)
        self.assertIn("content_copy", html)
        self.assertIn(
            'data-copy="%s"' % money_amount(row.price).replace(",", ""),
            html,
        )

        response = self.client.get(reverse("bom:home"))
        self.assertEqual(response.status_code, 200)
        self.assertIn(reverse("bom:customers"), response.content.decode())

    def test_admin_can_delete_customer(self):
        response = self.client.get(
            reverse("bom:customer-delete", kwargs={"customer_id": self.customer.id})
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Customer.objects.filter(pk=self.customer.id).exists())

    def test_customers_list_and_create(self):
        response = self.client.get(reverse("bom:customers"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.customer.name)

        response = self.client.post(
            reverse("bom:customer-create"),
            {
                "name": "New Buyer",
                "code": "NB",
                "contact_name": "",
                "email": "",
                "phone": "",
                "address": "",
                "tax_id": "",
                "notes": "",
                "is_active": "on",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            Customer.objects.filter(
                organization=self.organization, name="New Buyer"
            ).exists()
        )

    def test_customers_list_search_autocomplete(self):
        response = self.client.get(reverse("bom:customers"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode("utf-8")
        self.assertIn('class="bom-input autocomplete"', html)
        self.assertIn(".autocomplete(", html)
        self.assertIn(self.customer.name, html)
        self.assertIn("JSON.parse(", html)
        self.assertIn("form.submit()", html)
        # Customers search is name__icontains with no quote stripping;
        # do not wrap the selected value in quotes (unlike dashboard/report).
        self.assertIn("input.value = val;", html)
        self.assertNotIn('input.value = `"${val}"`;', html)

    def test_customers_list_search_by_exact_name(self):
        response = self.client.get(
            reverse("bom:customers"), {"q": self.customer.name}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.customer.name)
        self.assertIn(self.customer, response.context["customers"])
        # Quoted query (old autocomplete behavior) must not match.
        response = self.client.get(
            reverse("bom:customers"), {"q": f'"{self.customer.name}"'}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["customers"]), 0)

    def test_customer_info_inline_material_picker(self):
        customer_url = reverse(
            "bom:customer-info", kwargs={"customer_id": self.customer.id}
        )
        create_url = reverse(
            "bom:customer-price-create", kwargs={"customer_id": self.customer.id}
        )
        preview_url = (
            reverse(
                "bom:part-customer-price-create-for-customer",
                kwargs={
                    "part_id": self.part.id,
                    "customer_id": self.customer.id,
                },
            )
            + "?from=customer"
        )

        # Empty create deep link lands on the inline picker.
        response = self.client.get(create_url)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, customer_url)

        response = self.client.get(customer_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="price-load-form"')
        self.assertContains(response, "price-add-inline")
        self.assertContains(response, 'id="id_part"')
        self.assertContains(response, create_url)
        html = response.content.decode()
        form_idx = html.find('id="price-load-form"')
        current_idx = html.find("Current prices")
        if current_idx < 0:
            current_idx = html.find("قیمت‌های جاری")
        self.assertGreater(form_idx, -1)
        self.assertGreater(current_idx, -1)
        self.assertLess(
            form_idx,
            current_idx,
            "Material picker should sit above Current prices",
        )
        panel_html = html[form_idx:current_idx]
        self.assertNotRegex(
            panel_html,
            r">\s*(Cancel|انصراف)\s*<",
            "embedded Material picker should not include Cancel",
        )
        # Header no longer links to the intermediate create page.
        self.assertNotRegex(
            html,
            r'href="' + create_url + r'"[^>]*>\s*<i[^>]*>add</i>',
        )

        response = self.client.post(
            create_url,
            {
                "action": "preview",
                "part": self.part.full_part_number(),
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, preview_url)

        response = self.client.post(
            create_url,
            {"action": "preview", "part": "not-a-real-part"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, customer_url)

    def test_export_prices_columns(self):
        create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("20")
        )
        response = self.client.get(
            reverse(
                "bom:customer-export-prices", kwargs={"customer_id": self.customer.id}
            )
            + "?format=csv"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv")
        body = response.content.decode("utf-8")
        self.assertIn("کد متریال", body)
        self.assertIn("قیمت", body)
        self.assertIn("مقدار سفارش (کیلوگرم)", body)
        self.assertIn(self.part.full_part_number(), body)

    def test_part_info_customers_tab_context(self):
        # Names reverse of create order so A→Z would put Alpha first; newest-first
        # should put Zulu (created last) first in the #customers table.
        alpha = create_a_fake_customer(self.organization, name="Alpha Buyer")
        zulu = create_a_fake_customer(self.organization, name="Zulu Buyer")
        alpha_row = create_a_fake_customer_price(alpha, self.part)
        zulu_row = create_a_fake_customer_price(zulu, self.part)
        response = self.client.get(
            reverse("bom:part-info", kwargs={"part_id": self.part.id})
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, zulu.name)
        self.assertIn("customer_prices", response.context)
        self.assertEqual(
            [row.id for row in response.context["customer_prices"]],
            [zulu_row.id, alpha_row.id],
        )
        # Inline Add Price panel above the table (one-row picker, no Cancel).
        self.assertContains(response, 'id="price-load-form"')
        self.assertContains(response, "price-add-inline")
        self.assertContains(
            response,
            reverse(
                "bom:part-customer-price-create", kwargs={"part_id": self.part.id}
            ),
        )
        html = response.content.decode()
        customers_idx = html.find('id="customers"')
        load_form_idx = html.find('id="price-load-form"', customers_idx)
        table_wrap_idx = html.find("bom-table-wrap", customers_idx)
        self.assertGreater(load_form_idx, -1)
        self.assertGreater(table_wrap_idx, -1)
        self.assertLess(
            load_form_idx,
            table_wrap_idx,
            "Add Price panel should sit above the prices table",
        )
        panel_html = html[load_form_idx:table_wrap_idx]
        self.assertNotIn("{% trans", panel_html)
        self.assertNotRegex(
            panel_html,
            r">\s*(Cancel|انصراف)\s*<",
            "embedded Add Price picker should not include Cancel",
        )
        self.assertTrue(
            "Add Price" in html or "افزودن قیمت" in html,
            "visible Add Price label missing from customers table",
        )
        add_path = reverse(
            "bom:part-customer-price-create-for-customer",
            kwargs={
                "part_id": self.part.id,
                "customer_id": zulu.id,
            },
        )
        self.assertIn(add_path, html)
        self.assertIn("from=part", html)
        self.assertIn(f"part_revision_id={self.part.latest().id}", html)
        self.assertRegex(
            html,
            r'aria-label="[^"]*(Add price for|افزودن قیمت)',
        )
        self.assertRegex(
            html,
            r'<i class="material-icons text-base"[^>]*>add</i>\s*(Add Price|افزودن قیمت)',
        )

    def test_attach_current_profit_percents_tracks_bom_change(self):
        from bom.models import SellerPart

        row = create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("20")
        )
        annotated = attach_current_profit_percents(
            [row], currency=self.organization.currency
        )
        current_base = customer_price_current_base(
            self.part, currency=self.organization.currency
        )
        self.assertEqual(
            annotated[0].current_profit_percent,
            implied_profit_percent(current_base, row.price),
        )

        seller_part = SellerPart.objects.filter(
            manufacturer_part__part=self.part
        ).first()
        seller_part.unit_cost = Money(80, self.organization.currency)
        seller_part.save()
        self.part.latest().clear_bom_unit_cost_cache()
        self.part.__dict__.pop("_optimal_seller_result", None)
        self.part.__dict__.pop("_optimal_seller_qty", None)

        refreshed = attach_current_profit_percents(
            CustomerPrice.objects.filter(pk=row.pk).select_related("part"),
            currency=self.organization.currency,
        )[0]
        self.assertEqual(refreshed.profit_percent, Decimal("20.00"))
        new_base = customer_price_current_base(
            self.part, currency=self.organization.currency
        )
        self.assertEqual(
            refreshed.current_profit_percent,
            implied_profit_percent(new_base, refreshed.price),
        )
        self.assertGreater(
            refreshed.current_profit_percent, refreshed.profit_percent
        )

    def test_part_info_customers_shows_confirmed_and_current_profit(self):
        row = create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("20")
        )
        # Drop today's BoM cost so current implied % diverges from confirmed.
        from bom.models import SellerPart

        seller_part = SellerPart.objects.filter(
            manufacturer_part__part=self.part
        ).first()
        seller_part.unit_cost = Money(80, self.organization.currency)
        seller_part.save()
        self.part.latest().clear_bom_unit_cost_cache()
        self.part.__dict__.pop("_optimal_seller_result", None)
        self.part.__dict__.pop("_optimal_seller_qty", None)

        response = self.client.get(
            reverse("bom:part-info", kwargs={"part_id": self.part.id})
        )
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertRegex(
            html,
            r"Confirmed profit<br>\(%\)|سود تأیید شده<br>\(درصد\)",
        )
        self.assertRegex(
            html,
            r"Current profit<br>\(%\)|سود فعلی<br>\(درصد\)",
        )
        annotated = response.context["customer_prices"]
        self.assertEqual(len(annotated), 1)
        self.assertEqual(annotated[0].profit_percent, Decimal("20.00"))
        expected_current = implied_profit_percent(
            customer_price_current_base(
                self.part, currency=self.organization.currency
            ),
            row.price,
        )
        self.assertEqual(annotated[0].current_profit_percent, expected_current)
        self.assertNotEqual(
            annotated[0].current_profit_percent, annotated[0].profit_percent
        )
        self.assertContains(response, str(expected_current))

    def test_customer_info_shows_confirmed_and_current_profit(self):
        # Older row lands in history (excluded from current after LI-33).
        older = create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("15")
        )
        row = create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("25")
        )
        response = self.client.get(
            reverse("bom:customer-info", kwargs={"customer_id": self.customer.id})
        )
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertRegex(
            html,
            r"Confirmed profit<br>\(%\)|سود تأیید شده<br>\(درصد\)",
        )
        self.assertRegex(
            html,
            r"Current profit<br>\(%\)|سود فعلی<br>\(درصد\)",
        )
        latest = response.context["latest_prices"]
        self.assertEqual(len(latest), 1)
        expected_current = implied_profit_percent(
            customer_price_current_base(
                self.part, currency=self.organization.currency
            ),
            row.price,
        )
        self.assertEqual(latest[0].current_profit_percent, expected_current)
        history = list(response.context["price_history"])
        self.assertEqual([h.id for h in history], [older.id])
        self.assertEqual(
            history[0].current_profit_percent,
            implied_profit_percent(
                customer_price_current_base(
                    self.part, currency=self.organization.currency
                ),
                older.price,
            ),
        )

    def test_part_customer_price_create(self):
        create_url = reverse(
            "bom:part-customer-price-create", kwargs={"part_id": self.part.id}
        )
        part_customers_url = (
            reverse("bom:part-info", kwargs={"part_id": self.part.id}) + "#customers"
        )

        # Deep link lands on the inline panel on part-info.
        response = self.client.get(create_url)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, part_customers_url)

        response = self.client.get(
            reverse("bom:part-info", kwargs={"part_id": self.part.id})
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.customer.name)
        self.assertContains(response, 'id="id_customer"')
        self.assertContains(response, 'id="price-load-form"')
        # Customer picker is autocomplete text input (not a <select>).
        self.assertRegex(
            response.content.decode(),
            r'<input[^>]*id="id_customer"',
        )

        response = self.client.post(
            create_url,
            {
                "action": "confirm",
                "part": self.part.id,
                "customer": self.customer.id,
                "profit_percent": "15",
                "price": str(
                    self._tier_price(
                        self.part.latest().bom_unit_cost_at_quantity(1),
                        Decimal("15"),
                    ).amount
                ),
                "reference_price": str(
                    self._tier_price(
                        self.part.latest().bom_unit_cost_at_quantity(1),
                        Decimal("15"),
                    ).amount
                ),
                "quantity": "1",
                "note": "from part",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, part_customers_url)
        row = CustomerPrice.objects.get(customer=self.customer, part=self.part)
        self.assertEqual(row.quantity, 1)
        self.assertEqual(row.profit_percent, Decimal("15.00"))
        self.assertEqual(row.note, "from part")

    def test_part_customer_price_create_preview(self):
        part_revision = self.part.latest()
        base_cost = part_revision.bom_unit_cost_at_quantity(1)
        expected_price = self._tier_price(base_cost, Decimal("20"))
        preview_path = reverse(
            "bom:part-customer-price-create-for-customer",
            kwargs={
                "part_id": self.part.id,
                "customer_id": self.customer.id,
            },
        )
        preview_url = f"{preview_path}?from=part"
        cancel_url = (
            reverse("bom:part-info", kwargs={"part_id": self.part.id}) + "#customers"
        )

        response = self.client.post(
            reverse(
                "bom:part-customer-price-create", kwargs={"part_id": self.part.id}
            ),
            {
                "action": "preview",
                "customer": self.customer.name,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, preview_url)

        response = self.client.get(preview_url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["show_preview"])
        self.assertEqual(response.context["cancel_url"], cancel_url)
        self.assertContains(response, str(base_cost.amount))
        self.assertContains(response, str(expected_price.amount))
        html = response.content.decode()
        self.assertTrue(
            "Confirm price" in html or "تأیید قیمت" in html,
            "confirm price action missing",
        )
        self.assertTrue(
            "Prices by profit %" in html or ("قیمت" in html and "سود" in html),
            "profit tier panel missing",
        )
        self.assertIn(preview_path, html)
        self.assertIn('name="from" value="part"', html)
        # Part-locked create-for-customer: selection is fixed — no Cancel/Preview.
        self.assertNotRegex(
            html,
            r'price-summary-select__actions[^>]*>[\s\S]*?(Cancel|انصراف|Preview|پیش‌نمایش)',
        )
        self.assertNotRegex(
            html,
            r'class="bom-nav-link"[^>]*>\s*(Cancel|انصراف)\s*<',
        )
        self.assertNotContains(response, 'id="id_customer"')
        # No peer prices → section stays on screen but is skipped when printing.
        self.assertRegex(
            html,
            r'id="price-review-peer-prices"[^>]*class="[^"]*printer-hide',
        )
        self.assertFalse(CustomerPrice.objects.filter(customer=self.customer).exists())

        response = self.client.post(
            reverse(
                "bom:part-customer-price-create", kwargs={"part_id": self.part.id}
            ),
            {
                "action": "preview",
                "customer": str(self.customer.id),
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, preview_url)
        response = self.client.get(preview_url)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertTrue(
            "Confirm price" in html or "تأیید قیمت" in html,
            "confirm price action missing",
        )
    def test_resolve_customer_for_organization(self):
        resolved = _resolve_customer_for_organization(
            self.organization, str(self.customer.pk)
        )
        self.assertEqual(resolved, self.customer)

        resolved = _resolve_customer_for_organization(
            self.organization, self.customer.name
        )
        self.assertEqual(resolved, self.customer)

        with self.assertRaises(ValidationError):
            _resolve_customer_for_organization(self.organization, "Unknown Buyer")

        inactive = create_a_fake_customer(self.organization, name="Inactive Buyer")
        inactive.is_active = False
        inactive.save()
        with self.assertRaises(ValidationError):
            _resolve_customer_for_organization(self.organization, inactive.name)

    def test_viewer_cannot_create_part_customer_price(self):
        self.profile.role = "V"
        self.profile.save()
        response = self.client.get(
            reverse(
                "bom:part-customer-price-create", kwargs={"part_id": self.part.id}
            ),
            HTTP_REFERER=reverse("bom:part-info", kwargs={"part_id": self.part.id}),
        )
        self.assertIn(response.status_code, (302, 307))
        self.assertFalse(CustomerPrice.objects.exists())

    def test_viewer_cannot_access_price_create(self):
        self.profile.role = "V"
        self.profile.save()
        response = self.client.get(
            reverse(
                "bom:customer-price-create", kwargs={"customer_id": self.customer.id}
            ),
            HTTP_REFERER=reverse("bom:customer-info", kwargs={"customer_id": self.customer.id}),
        )
        self.assertIn(response.status_code, (302, 307))
        response = self.client.post(
            reverse(
                "bom:customer-price-create", kwargs={"customer_id": self.customer.id}
            ),
            self._confirm_payload(Decimal("20"), Decimal("100"), note=""),
            HTTP_REFERER=reverse("bom:customer-info", kwargs={"customer_id": self.customer.id}),
        )
        self.assertIn(response.status_code, (302, 307))
        self.assertFalse(CustomerPrice.objects.exists())

    def test_latest_prices_by_customer_includes_all(self):
        # Names reverse of create order so A→Z would put Alpha first; newest-first
        # should put Zulu (created last) first.
        alpha = create_a_fake_customer(self.organization, name="Alpha Buyer")
        zulu = create_a_fake_customer(self.organization, name="Zulu Buyer")
        create_a_fake_customer_price(
            alpha, self.part, profit_percent=Decimal("10")
        )
        create_a_fake_customer_price(
            alpha, self.part, profit_percent=Decimal("30")
        )
        create_a_fake_customer_price(
            zulu, self.part, profit_percent=Decimal("25")
        )

        latest = list(self.part.latest_prices_by_customer(self.organization))
        self.assertEqual(
            [row.customer_id for row in latest],
            [zulu.id, alpha.id],
        )
        by_customer = {row.customer_id: row for row in latest}
        self.assertEqual(by_customer[alpha.id].profit_percent, Decimal("30.00"))
        self.assertEqual(by_customer[zulu.id].profit_percent, Decimal("25.00"))

    def test_customer_price_create_preview(self):
        other_customer = create_a_fake_customer(
            self.organization, name="Peer Buyer"
        )
        create_a_fake_customer_price(other_customer, self.part)
        # Selected customer's prior price must still appear in the latest-prices table.
        create_a_fake_customer_price(self.customer, self.part)

        part_revision = self.part.latest()
        base_cost = part_revision.bom_unit_cost_at_quantity(1)
        expected_price = self._tier_price(base_cost, Decimal("20"))
        preview_url = (
            reverse(
                "bom:part-customer-price-create-for-customer",
                kwargs={
                    "part_id": self.part.id,
                    "customer_id": self.customer.id,
                },
            )
            + "?from=customer"
        )
        cancel_url = reverse(
            "bom:customer-info", kwargs={"customer_id": self.customer.id}
        )

        response = self.client.post(
            reverse(
                "bom:customer-price-create", kwargs={"customer_id": self.customer.id}
            ),
            {
                "action": "preview",
                "part": self.part.full_part_number(),
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, preview_url)

        response = self.client.get(preview_url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["show_preview"])
        self.assertEqual(response.context["cancel_url"], cancel_url)
        self.assertContains(response, str(base_cost.amount))
        self.assertContains(response, str(expected_price.amount))
        self.assertContains(response, "Peer Buyer")
        self.assertContains(response, self.customer.name)
        peer_prices = list(response.context["preview"]["peer_prices"])
        peer_ids = {row.customer_id for row in peer_prices}
        self.assertEqual(peer_ids, {self.customer.id, other_customer.id})
        adjusted = customer_price_adjusted_base(
            base_cost, currency=self.organization.currency
        )
        for peer_row in peer_prices:
            self.assertEqual(
                peer_row.current_profit_percent,
                implied_profit_percent(adjusted, peer_row.price),
            )
        html = response.content.decode()
        from bom.utils import currency_label

        curr = currency_label(self.organization.currency)
        peer_table = html[
            html.find('id="customer-price-peer-table"') : html.find(
                "</table>", html.find('id="customer-price-peer-table"')
            )
        ]
        self.assertRegex(
            peer_table,
            r"Confirmed profit<br>\(%\)|سود تأیید شده<br>\(درصد\)",
            "confirmed profit two-row header missing from latest prices table",
        )
        self.assertRegex(
            peer_table,
            r"Current profit<br>\(%\)|سود فعلی<br>\(درصد\)",
            "current profit two-row header missing from latest prices table",
        )
        self.assertRegex(
            peer_table,
            rf"BoM Cost<br>\({curr}\)|هزینه صورت مواد<br>\({curr}\)",
            "BoM Cost currency second-row header missing",
        )
        self.assertRegex(
            peer_table,
            rf"Price<br>\({curr}\)|قیمت<br>\({curr}\)",
            "Price currency second-row header missing",
        )
        self.assertRegex(
            peer_table,
            r"Order quantity<br>\(kg\)|مقدار سفارش<br>\(کیلوگرم\)",
            "Order quantity unit second-row header missing",
        )
        self.assertTrue(
            "latest prices" in html or "آخرین قیمت‌ها" in html,
            "latest prices table label missing",
        )
        self.assertNotIn("Other customers' latest prices", html)
        self.assertTrue(
            "Confirm price" in html or "تأیید قیمت" in html,
            "confirm price action missing",
        )
        self.assertTrue(
            "Prices by profit %" in html or ("قیمت" in html and "سود" in html),
            "profit tier panel missing",
        )
        self.assertRegex(html, r'id="price-review-peer-prices"(?![^>]*printer-hide)')
        self.assertContains(response, "45")
        self.assertContains(response, str(self._tier_price(base_cost, Decimal("30")).amount))
        self.assertTrue(
            "Adjusted base (BoM)" in html or "پایه تعدیل‌شده (BoM)" in html,
            "adjusted base label missing",
        )
        # Non-product: Cost + Adjusted base (no Overhead row in pricing summary).
        summary_idx = html.find("Pricing summary")
        if summary_idx < 0:
            summary_idx = html.find("خلاصه قیمت")
        self.assertGreater(summary_idx, -1)
        summary_html = html[summary_idx : html.find('id="price-review-rest"', summary_idx)]
        self.assertTrue(
            ">Cost<" in summary_html or ">هزینه<" in summary_html,
            "non-product Cost label missing from pricing summary",
        )
        self.assertNotIn('id="specs-overhead"', summary_html)
        # Overhead may appear elsewhere; pricing-summary rows should not include it.
        overhead_row = re.search(
            r"<dt>\s*(Overhead|سربار)\s*</dt>",
            summary_html,
        )
        self.assertIsNone(overhead_row, "non-product summary should not list Overhead")
        self.assertIn('name="from" value="customer"', html)
        # Material selection lives inside Pricing summary as a summary-list row.
        self.assertContains(response, 'id="price-load-form"')
        self.assertNotContains(response, 'id="price-input-panel"')
        self.assertContains(response, "price-summary-list__row--field")
        field_idx = html.find("price-summary-list__row--field")
        self.assertGreater(field_idx, summary_idx)
        # Print sits before Pricing summary (outside the section), not under confirm.
        print_idx = html.find('id="price-review-print-button"')
        self.assertGreater(print_idx, -1)
        self.assertLess(print_idx, summary_idx)
        self.assertNotIn(
            'id="price-review-print-button"',
            html[html.find('id="price-summary-and-tiers"') :],
        )
        # Print header: one Customer Price Review, no logo, no redundant Price Review h4.
        self.assertTrue(
            "Customer Price Review" in html or "بازبینی قیمت مشتری" in html,
            "print header title missing",
        )
        # Match class token printer-doc only (not printer-doc-title / -meta / -text).
        self.assertEqual(
            len(re.findall(r'class="[^"]*(?<![\w-])printer-doc(?![\w-])[^"]*"', html)),
            1,
        )
        self.assertNotIn("printer-logo", html)
        self.assertNotRegex(
            html,
            r'<h4[^>]*class="[^"]*printer-show[^"]*"[^>]*>\s*(Price Review|بازبینی قیمت)\s*</h4>',
        )
        self.assertIsNotNone(response.context["print_generated_at"])
        # Preview must not create an additional price for the selected customer.
        self.assertEqual(
            CustomerPrice.objects.filter(customer=self.customer).count(), 1
        )

    def test_customer_price_create_confirm_from_peer_price(self):
        peer_customer = create_a_fake_customer(
            self.organization, name="Peer Buyer"
        )
        peer_row = create_a_fake_customer_price(peer_customer, self.part)

        response = self.client.post(
            reverse(
                "bom:customer-price-create", kwargs={"customer_id": self.customer.id}
            ),
            self._confirm_payload(
                peer_row.profit_percent,
                peer_row.price.amount,
                note="peer",
            ),
        )
        self.assertEqual(response.status_code, 302)
        row = CustomerPrice.objects.get(customer=self.customer, part=self.part)
        self.assertEqual(row.note, "peer")
        self.assertEqual(row.price, peer_row.price)
        self.assertFalse(row.is_manual_price)

    def test_customer_price_create_confirm(self):
        part_revision = self.part.latest()
        base_cost = part_revision.bom_unit_cost_at_quantity(1)
        tier_price = self._tier_price(base_cost, Decimal("20"))

        response = self.client.post(
            reverse(
                "bom:customer-price-create", kwargs={"customer_id": self.customer.id}
            ),
            self._confirm_payload(
                Decimal("20"), tier_price.amount, note="confirmed"
            ),
        )
        self.assertEqual(response.status_code, 302)
        row = CustomerPrice.objects.get(customer=self.customer, part=self.part)
        self.assertEqual(row.note, "confirmed")
        self.assertEqual(row.base_cost, base_cost)
        self.assertEqual(row.price, tier_price)

    def test_customer_price_create_persists_order_quantity(self):
        part_revision = self.part.latest()
        base_cost = part_revision.bom_unit_cost_at_quantity(1)
        tier_price = self._tier_price(base_cost, Decimal("20"))

        response = self.client.post(
            reverse(
                "bom:customer-price-create", kwargs={"customer_id": self.customer.id}
            ),
            self._confirm_payload(
                Decimal("20"),
                tier_price.amount,
                note="qty order",
                quantity=250,
            ),
        )
        self.assertEqual(response.status_code, 302)
        row = CustomerPrice.objects.get(customer=self.customer, part=self.part)
        self.assertEqual(row.quantity, 250)
        self.assertEqual(row.note, "qty order")

        qty_header = re.compile(
            r"Order quantity<br>\(kg\)|مقدار سفارش<br>\(کیلوگرم\)"
        )
        customer_info = self.client.get(
            reverse("bom:customer-info", kwargs={"customer_id": self.customer.id})
        )
        self.assertEqual(customer_info.status_code, 200)
        self.assertRegex(customer_info.content.decode(), qty_header)
        self.assertContains(customer_info, "250")

        part_info = self.client.get(
            reverse("bom:part-info", kwargs={"part_id": self.part.id})
        )
        self.assertEqual(part_info.status_code, 200)
        self.assertRegex(part_info.content.decode(), qty_header)
        self.assertContains(part_info, "250")

    def test_order_quantity_displays_thousands_separator(self):
        from bom.templatetags.bom_i18n import grouped_number

        part_revision = self.part.latest()
        base_cost = part_revision.bom_unit_cost_at_quantity(1)
        tier_price = self._tier_price(base_cost, Decimal("20"))

        response = self.client.post(
            reverse(
                "bom:customer-price-create", kwargs={"customer_id": self.customer.id}
            ),
            self._confirm_payload(
                Decimal("20"),
                tier_price.amount,
                note="big qty",
                quantity="10,000",
            ),
        )
        self.assertEqual(response.status_code, 302)
        row = CustomerPrice.objects.get(customer=self.customer, part=self.part)
        self.assertEqual(row.quantity, 10000)

        formatted = grouped_number(row.quantity)
        self.assertEqual(formatted, "10,000")

        customer_info = self.client.get(
            reverse("bom:customer-info", kwargs={"customer_id": self.customer.id})
        )
        self.assertContains(customer_info, formatted)

        part_info = self.client.get(
            reverse("bom:part-info", kwargs={"part_id": self.part.id})
        )
        self.assertContains(part_info, formatted)

        edit_url = reverse(
            "bom:customer-price-edit", kwargs={"customer_price_id": row.id}
        )
        edit_get = self.client.get(edit_url)
        self.assertEqual(edit_get.status_code, 200)
        self.assertRegex(
            edit_get.content.decode(),
            r'name="quantity"[^>]*class="[^"]*bom-price-input',
        )

    def test_preview_shows_bom_overview(self):
        part_revision = self.part.latest()
        part_revision.material = "with_loi"
        part_revision.save()

        preview_url = (
            reverse(
                "bom:part-customer-price-create-for-customer",
                kwargs={
                    "part_id": self.part.id,
                    "customer_id": self.customer.id,
                },
            )
            + "?from=customer"
        )
        response = self.client.post(
            reverse(
                "bom:customer-price-create", kwargs={"customer_id": self.customer.id}
            ),
            {
                "action": "preview",
                "part": self.part.full_part_number(),
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, preview_url)

        response = self.client.get(preview_url)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertTrue(
            "BoM Overview" in html or "نمای کلی BoM" in html,
            "BoM overview heading missing",
        )
        self.assertContains(response, "indented-bom-overview")
        # Footer: Total BoM (materials) + Overhead + Total (matches unit cost).
        self.assertTrue(
            "Total BoM" in html or "جمع BoM" in html,
            "Total BoM footer label missing",
        )
        self.assertTrue(
            "Overhead" in html or "سربار" in html,
            "Overhead footer label missing",
        )
        tfoot_at = html.find("<tfoot>")
        self.assertGreater(tfoot_at, -1)
        tfoot = html[tfoot_at : html.find("</tfoot>", tfoot_at)]
        self.assertTrue(
            "Total BoM" in tfoot or "جمع BoM" in tfoot,
            "Total BoM missing from table footer",
        )
        self.assertTrue(
            "Overhead" in tfoot or "سربار" in tfoot,
            "Overhead missing from table footer",
        )
        self.assertTrue(
            ">Total<" in tfoot or ">جمع<" in tfoot,
            "Total missing from table footer",
        )
        self.assertNotContains(response, 'id="overview-print-button"')
        self.assertContains(response, 'id="price-review-print-button"')
        self.assertContains(response, "bomPrint")
        # Product/BoM: Pricing summary shows BoM Cost, Overhead, Adjusted base.
        summary_idx = html.find("Pricing summary")
        if summary_idx < 0:
            summary_idx = html.find("خلاصه قیمت")
        self.assertGreater(summary_idx, -1)
        summary_html = html[summary_idx : html.find('id="price-review-rest"', summary_idx)]
        self.assertTrue(
            "BoM Cost" in summary_html or "هزینه صورت مواد" in summary_html,
            "BoM Cost missing from product pricing summary",
        )
        self.assertRegex(
            summary_html,
            r"<dt>\s*(Overhead|سربار)\s*</dt>",
            "Overhead missing from product pricing summary",
        )
        self.assertTrue(
            "BoM + Overhead" in summary_html
            or "صورت مواد + سربار" in summary_html,
            "BoM + Overhead missing from product pricing summary",
        )
        print_idx = html.find('id="price-review-print-button"')
        self.assertGreater(print_idx, -1)
        self.assertLess(print_idx, summary_idx)
        self.assertNotIn(
            'id="price-review-print-button"',
            html[html.find('id="price-summary-and-tiers"') :],
        )
        # Currency once in cost column headers; row JS formats amount only.
        from bom.utils import currency_label

        curr = currency_label(self.organization.currency)
        self.assertIn(f"({curr})", html)
        # Cost headers: label, then currency on the next line.
        self.assertRegex(html, rf"Unit Cost<br>\({curr}\)|قیمت واحد<br>\({curr}\)")
        self.assertRegex(html, rf"Cost in BoM<br>\({curr}\)|قیمت در BoM<br>\({curr}\)")
        self.assertNotIn("style: 'currency'", html)
        self.assertNotIn('style: "currency"', html)
        self.assertLess(
            summary_idx,
            html.find('id="price-review-rest"'),
        )
        self.assertLess(
            html.find('id="price-review-rest"'),
            html.find('id="price-review-bom"'),
        )
        self.assertLess(
            html.find('id="price-selection-panel"'),
            html.find('id="bom-indented"'),
        )
        # Print CSS: page break before peer prices (and BoM), matching #price-review-bom.
        from pathlib import Path

        css = (
            Path(settings.BASE_DIR)
            / "bom"
            / "static"
            / "bom"
            / "css"
            / "customer-price-create.css"
        ).read_text()
        self.assertRegex(css, r"@page\s+price-review\s*\{[^}]*size:\s*A5\s+landscape")
        self.assertRegex(css, r"@page\s+price-review\s*\{[^}]*margin:\s*8mm")
        self.assertNotRegex(css, r"@page\s+price-review\s*\{[^}]*portrait")
        self.assertRegex(
            css,
            r"body\.printing-price-review\s*\{[^}]*line-height:\s*1\.8",
        )
        self.assertRegex(
            css,
            r"body\.printing-price-review\s+#price-review-bom\s*\{[^}]*"
            r"line-height:\s*1\.8",
        )
        self.assertRegex(
            css,
            r"#price-review-peer-prices,\s*"
            r"(?:body\.printing-price-review\s+)?#price-review-bom\s*\{[^}]*"
            r"page-break-before:\s*always",
        )
        self.assertRegex(
            css,
            r"body\.printing-price-review\s+#customer-price-peer-table\s+th,\s*"
            r"body\.printing-price-review\s+#customer-price-peer-table\s+td\s*\{[^}]*"
            r"text-align:\s*center",
        )
        self.assertIn('id="price-review-peer-prices"', html)
        # BoM Overview print: 8pt for all headers and body cells (incl. Description).
        self.assertRegex(
            css,
            r"#price-review-bom\s+#indented-bom-overview\s*\{[^}]*font-size:\s*8pt",
        )
        self.assertRegex(
            css,
            r"#price-review-bom\s+#indented-bom-overview\s+th,\s*"
            r"body\.printing-price-review\s+#price-review-bom\s+#indented-bom-overview\s+td\s*\{[^}]*"
            r"font-size:\s*8pt",
        )
        self.assertNotRegex(
            css,
            r"#price-review-bom\s+#indented-bom-overview\s+td:nth-child\(3\)\s*\{[^}]*"
            r"font-size:\s*[679]pt",
        )
        self.assertRegex(
            css,
            r"#price-review-bom\s+#indented-bom-overview\s+td:first-child[^{]*\{[^}]*"
            r"white-space:\s*nowrap",
        )
        self.assertRegex(
            css,
            r"#price-review-bom\s+#indented-bom-overview\s+th\.bom-num\s*\{[^}]*"
            r"white-space:\s*normal",
        )
        self.assertRegex(
            css,
            r"#price-review-bom\s+#indented-bom-overview\s+td\.bom-num[^{]*\{[^}]*"
            r"white-space:\s*nowrap",
        )
        self.assertNotRegex(
            css,
            r"#price-review-bom\s+#indented-bom-overview\s+td:first-child[^{]*\{[^}]*"
            r"width:\s*1%",
        )
        self.assertNotRegex(
            css,
            r"#price-review-bom\s+#indented-bom-overview\s+td:first-child[^{]*\{[^}]*"
            r"width:\s*18%",
        )
        self.assertNotRegex(
            css,
            r"#price-review-bom\s+#indented-bom-overview\s+td:first-child[^{]*\{[^}]*"
            r"min-width:\s*(?:0|5\.5em)",
        )
        # Cost cols: no width:1%; header <br> + nowrap body should be enough.
        self.assertNotRegex(
            css,
            r"#price-review-bom\s+#indented-bom-overview\s+th\.bom-num\s*\{[^}]*"
            r"width:\s*1%",
        )
        self.assertRegex(
            css,
            r"#price-review-bom\s+#indented-bom-overview\s+td:nth-child\(6\),\s*"
            r"body\.printing-price-review\s+#price-review-bom\s+#indented-bom-overview\s+"
            r"td:nth-child\(7\)\s*\{[^}]*white-space:\s*nowrap",
        )
    def test_get_with_part_id_shows_preview(self):
        preview_url = (
            reverse(
                "bom:part-customer-price-create-for-customer",
                kwargs={
                    "part_id": self.part.id,
                    "customer_id": self.customer.id,
                },
            )
            + "?from=customer"
        )
        response = self.client.get(
            reverse(
                "bom:customer-price-create", kwargs={"customer_id": self.customer.id}
            )
            + f"?part_id={self.part.id}"
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, preview_url)

        response = self.client.get(preview_url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["show_preview"])
        self.assertEqual(
            response.context["cancel_url"],
            reverse("bom:customer-info", kwargs={"customer_id": self.customer.id}),
        )
        self.assertContains(response, self.part.full_part_number())

    def test_peer_list_created_uses_user_date(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from django.utils import timezone

        from bom.constants import CALENDAR_JALALI
        from bom.datetime_format import format_date, format_datetime

        other_customer = create_a_fake_customer(
            self.organization, name="Peer Buyer"
        )
        row = create_a_fake_customer_price(
            other_customer, self.part, profit_percent=Decimal("20.00")
        )
        tehran = ZoneInfo("Asia/Tehran")
        row.created_at = datetime(2026, 8, 23, 12, 30, tzinfo=tehran)
        row.save(update_fields=["created_at"])
        self.profile.calendar = CALENDAR_JALALI
        self.profile.save(update_fields=["calendar"])

        preview_url = reverse(
            "bom:part-customer-price-create-for-customer",
            kwargs={
                "part_id": self.part.id,
                "customer_id": self.customer.id,
            },
        )
        with timezone.override("Asia/Tehran"):
            expected_date = format_date(row.created_at, calendar=CALENDAR_JALALI)
            datetime_full = format_datetime(row.created_at, calendar=CALENDAR_JALALI)
            response = self.client.get(preview_url)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        peer_table = html[
            html.find('id="customer-price-peer-table"') : html.find(
                "</table>", html.find('id="customer-price-peer-table"')
            )
        ]
        self.assertIn(expected_date, peer_table)
        self.assertNotIn(datetime_full, peer_table)
        # Display profit without decimals; keep full precision in data attrs.
        self.assertRegex(
            peer_table,
            r"<td class=\"text-normal td-med text-center\">20</td>",
        )
        self.assertNotIn(">20.00<", peer_table)
        self.assertIn('data-profit-percent="20.00"', peer_table)
        # Amount-only money cells; currency lives in the header second row.
        from bom.templatetags.bom_i18n import money_amount
        from bom.utils import currency_label

        curr = currency_label(self.organization.currency)
        self.assertIn(money_amount(row.base_cost), peer_table)
        self.assertIn(money_amount(row.price), peer_table)
        self.assertNotIn("bom-copy-amount", peer_table)
        self.assertRegex(
            peer_table,
            rf"(?:BoM Cost|هزینه صورت مواد)<br>\({re.escape(curr)}\)",
        )
        self.assertRegex(
            peer_table,
            r"Confirmed profit<br>\(%\)|سود تأیید شده<br>\(درصد\)",
        )
        self.assertNotRegex(
            peer_table,
            rf"<td class=\"text-normal td-med text-center\">[^<]*{re.escape(curr)}[^<]*</td>",
        )
        self.assertIn('class="text-normal td-med text-center"', peer_table)

    def test_price_history_shows_jalali_created_at(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from django.utils import timezone

        from bom.constants import CALENDAR_JALALI
        from bom.datetime_format import format_datetime

        # History excludes the current (newest) row; date the older history row.
        row = create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("10")
        )
        create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("30")
        )
        tehran = ZoneInfo("Asia/Tehran")
        row.created_at = datetime(2026, 8, 23, 12, 30, tzinfo=tehran)
        row.save(update_fields=["created_at"])
        self.profile.calendar = CALENDAR_JALALI
        self.profile.save(update_fields=["calendar"])

        translation.activate("fa-IR")
        with timezone.override("Asia/Tehran"):
            expected = format_datetime(row.created_at, calendar=CALENDAR_JALALI)
            response = self.client.get(
                reverse("bom:customer-info", kwargs={"customer_id": self.customer.id})
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, expected)
        # Gregorian localized fa_IR form (e.g. "۲۴ اوت ۲۰۲۶، ساعت ۱۲:۳۰")
        self.assertNotContains(response, "اوت")
        self.assertNotContains(response, "Aug. 23, 2026")
        self.assertNotContains(response, "2026-08-23")

    def test_price_history_respects_gregorian_calendar_preference(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from django.utils import timezone

        from bom.constants import CALENDAR_GREGORIAN, CALENDAR_JALALI
        from bom.datetime_format import format_datetime

        row = create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("10")
        )
        create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("30")
        )
        tehran = ZoneInfo("Asia/Tehran")
        row.created_at = datetime(2026, 8, 23, 12, 30, tzinfo=tehran)
        row.save(update_fields=["created_at"])
        self.profile.calendar = CALENDAR_GREGORIAN
        self.profile.save(update_fields=["calendar"])

        with timezone.override("Asia/Tehran"):
            expected = format_datetime(row.created_at, calendar=CALENDAR_GREGORIAN)
            response = self.client.get(
                reverse("bom:customer-info", kwargs={"customer_id": self.customer.id})
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, expected)
        self.assertNotContains(
            response, format_datetime(row.created_at, calendar=CALENDAR_JALALI)
        )

    def test_settings_saves_calendar_preference(self):
        from bom.constants import CALENDAR_GREGORIAN

        response = self.client.post(
            reverse("bom:settings", kwargs={"tab_anchor": "user"}),
            {
                "submit-edit-user": "",
                "first_name": self.user.first_name,
                "last_name": self.user.last_name,
                "email": self.user.email,
                "calendar": CALENDAR_GREGORIAN,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.calendar, CALENDAR_GREGORIAN)

    def test_part_info_version_status_uses_user_datetime(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from django.utils import timezone

        from bom.constants import CALENDAR_JALALI
        from bom.datetime_format import format_datetime

        part_revision = self.part.latest()
        tehran = ZoneInfo("Asia/Tehran")
        part_revision.timestamp = datetime(2026, 8, 23, 12, 30, tzinfo=tehran)
        part_revision.save(update_fields=["timestamp"])
        self.profile.calendar = CALENDAR_JALALI
        self.profile.save(update_fields=["calendar"])

        with timezone.override("Asia/Tehran"):
            expected = format_datetime(
                part_revision.timestamp, calendar=CALENDAR_JALALI
            )
            response = self.client.get(
                reverse("bom:part-info", kwargs={"part_id": self.part.id})
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, expected)
        self.assertNotContains(response, "specs-revision-timestamp")

    def test_customer_info_lists_expose_edit_and_delete(self):
        row = create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("20")
        )
        response = self.client.get(
            reverse("bom:customer-info", kwargs={"customer_id": self.customer.id})
        )
        self.assertEqual(response.status_code, 200)
        edit_url = (
            reverse(
                "bom:customer-price-edit", kwargs={"customer_price_id": row.id}
            )
            + "?from=customer"
        )
        delete_url = (
            reverse(
                "bom:customer-price-delete", kwargs={"customer_price_id": row.id}
            )
            + "?from=customer"
        )
        self.assertContains(response, edit_url)
        self.assertContains(response, delete_url)
        # Single current row appears once; history excludes current prices.
        html = response.content.decode()
        self.assertEqual(html.count(edit_url), 1)
        self.assertEqual(html.count(delete_url), 1)

    def test_part_customers_tab_exposes_edit_and_delete(self):
        row = create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("20")
        )
        response = self.client.get(
            reverse("bom:part-info", kwargs={"part_id": self.part.id})
        )
        self.assertEqual(response.status_code, 200)
        edit_url = (
            reverse(
                "bom:customer-price-edit", kwargs={"customer_price_id": row.id}
            )
            + "?from=part"
        )
        delete_url = (
            reverse(
                "bom:customer-price-delete", kwargs={"customer_price_id": row.id}
            )
            + "?from=part"
        )
        self.assertContains(response, edit_url)
        self.assertContains(response, delete_url)

    def test_customer_price_delete_returns_to_source_list(self):
        row = create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("20")
        )
        response = self.client.get(
            reverse(
                "bom:customer-price-delete", kwargs={"customer_price_id": row.id}
            )
            + "?from=part"
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.url,
            reverse("bom:part-info", kwargs={"part_id": self.part.id}) + "#customers",
        )
        self.assertFalse(CustomerPrice.objects.filter(pk=row.id).exists())

        row = create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("20")
        )
        response = self.client.get(
            reverse(
                "bom:customer-price-delete", kwargs={"customer_price_id": row.id}
            )
            + "?from=customer"
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.url,
            reverse("bom:customer-info", kwargs={"customer_id": self.customer.id}),
        )
        self.assertFalse(CustomerPrice.objects.filter(pk=row.id).exists())

    def test_customer_price_edit_updates_and_returns_to_source_list(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        row = create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("20")
        )
        edit_url = (
            reverse(
                "bom:customer-price-edit", kwargs={"customer_price_id": row.id}
            )
            + "?from=part"
        )
        response = self.client.get(edit_url)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertTrue(
            "Edit Customer Price" in html or "ویرایش قیمت مشتری" in html,
            "edit customer price title missing",
        )
        self.assertContains(response, 'name="price"')
        self.assertContains(response, 'name="quantity"')
        self.assertContains(response, 'name="note"')
        self.assertContains(response, 'name="created_at"')

        new_price = row.base_cost.amount + Decimal("25")
        tehran = ZoneInfo("Asia/Tehran")
        new_created = datetime(2026, 1, 15, 10, 0, tzinfo=tehran)
        response = self.client.post(
            edit_url,
            {
                "price": str(new_price),
                "quantity": "5",
                "note": "adjusted",
                "created_at": new_created.strftime("%Y-%m-%dT%H:%M"),
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.url,
            reverse("bom:part-info", kwargs={"part_id": self.part.id}) + "#customers",
        )
        row.refresh_from_db()
        self.assertEqual(row.price.amount, new_price)
        self.assertEqual(row.quantity, 5)
        self.assertEqual(row.note, "adjusted")
        self.assertEqual(
            row.profit_percent,
            implied_profit_percent(row.base_cost, new_price),
        )
        self.assertTrue(row.is_manual_price)

        edit_url = (
            reverse(
                "bom:customer-price-edit", kwargs={"customer_price_id": row.id}
            )
            + "?from=customer"
        )
        response = self.client.post(
            edit_url,
            {
                "price": str(new_price),
                "quantity": "6",
                "note": "from customer",
                "created_at": new_created.strftime("%Y-%m-%dT%H:%M"),
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.url,
            reverse("bom:customer-info", kwargs={"customer_id": self.customer.id}),
        )
        row.refresh_from_db()
        self.assertEqual(row.quantity, 6)
        self.assertEqual(row.note, "from customer")

    def test_viewer_cannot_edit_or_delete_customer_price(self):
        row = create_a_fake_customer_price(
            self.customer, self.part, profit_percent=Decimal("20")
        )
        self.profile.role = "V"
        self.profile.save(update_fields=["role"])

        response = self.client.get(
            reverse(
                "bom:customer-price-edit", kwargs={"customer_price_id": row.id}
            ),
            HTTP_REFERER=reverse(
                "bom:customer-info", kwargs={"customer_id": self.customer.id}
            ),
        )
        self.assertIn(response.status_code, (302, 307))

        response = self.client.get(
            reverse(
                "bom:customer-price-delete", kwargs={"customer_price_id": row.id}
            ),
            HTTP_REFERER=reverse(
                "bom:customer-info", kwargs={"customer_id": self.customer.id}
            ),
        )
        self.assertIn(response.status_code, (302, 307))
        self.assertTrue(CustomerPrice.objects.filter(pk=row.id).exists())

    def test_customer_price_create_uses_selected_part_revision(self):
        """Preview/confirm on part/<id>/rev/<id>/ pins that revision, not latest()."""
        old_rev = self.part.latest()
        new_rev = create_a_fake_part_revision(
            self.part, None, description="Newer priced rev", revision="2"
        )
        new_rev.material = "no_bom"
        new_rev.save()
        self.assertNotEqual(old_rev.id, new_rev.id)
        self.assertEqual(self.part.latest().id, new_rev.id)
        # Seed a row so the customers table renders the Add Price deep link.
        create_a_fake_customer_price(self.customer, self.part)

        preview = customer_price_preview_context(
            self.part, self.customer, self.organization, part_revision=old_rev
        )
        self.assertEqual(preview["part_revision"].id, old_rev.id)

        history_customers = (
            reverse(
                "bom:part-info-history",
                kwargs={
                    "part_id": self.part.id,
                    "part_revision_id": old_rev.id,
                },
            )
            + "#customers"
        )
        response = self.client.get(
            reverse(
                "bom:part-info-history",
                kwargs={
                    "part_id": self.part.id,
                    "part_revision_id": old_rev.id,
                },
            )
        )
        self.assertEqual(response.status_code, 200)
        action = response.context["customer_price_action"]
        self.assertIn(f"part_revision_id={old_rev.id}", action)
        add_path = reverse(
            "bom:part-customer-price-create-for-customer",
            kwargs={
                "part_id": self.part.id,
                "customer_id": self.customer.id,
            },
        )
        html = response.content.decode()
        self.assertIn(add_path, html)
        self.assertIn(f"part_revision_id={old_rev.id}", html)

        preview_path = reverse(
            "bom:part-customer-price-create-for-customer",
            kwargs={
                "part_id": self.part.id,
                "customer_id": self.customer.id,
            },
        )
        preview_url = f"{preview_path}?from=part&part_revision_id={old_rev.id}"
        response = self.client.get(preview_url)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["show_preview"])
        self.assertEqual(
            response.context["preview"]["part_revision"].id, old_rev.id
        )
        self.assertEqual(response.context["cancel_url"], history_customers)

        base_cost = old_rev.bom_unit_cost_at_quantity(1)
        price = self._tier_price(base_cost, Decimal("15"))
        response = self.client.post(
            preview_url,
            {
                "action": "confirm",
                "part": self.part.id,
                "customer": self.customer.id,
                "part_revision_id": old_rev.id,
                "profit_percent": "15",
                "price": str(price.amount),
                "reference_price": str(price.amount),
                "quantity": "1",
                "note": "selected revision",
                "from": "part",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, history_customers)
        row = (
            CustomerPrice.objects.filter(
                customer=self.customer, part=self.part, note="selected revision"
            )
            .order_by("-id")
            .first()
        )
        self.assertIsNotNone(row)
        self.assertEqual(row.part_revision_id, old_rev.id)
        self.assertNotEqual(row.part_revision_id, new_rev.id)

    def _revision_line(self, part_revision):
        """Match Client HTML: LocaleMiddleware follows LANGUAGE_CODE (fa-IR)."""
        if part_revision is None:
            return "-"
        with translation.override(settings.LANGUAGE_CODE):
            labeled = translation.gettext("Rev: %(rev)s") % {
                "rev": part_revision.revision
            }
        if part_revision.description:
            return f"{labeled} · {part_revision.description}"
        return labeled

    def test_saved_price_surfaces_show_revision_inline(self):
        """Customer-info, part Customers tab, and peer list show labeled rev · description."""
        rev = self.part.latest()
        rev.revision = "A"
        rev.description = "Priced revision line"
        rev.save(update_fields=["revision", "description"])
        create_a_fake_customer_price(self.customer, self.part)
        expected = self._revision_line(rev)

        customer_info = self.client.get(
            reverse("bom:customer-info", kwargs={"customer_id": self.customer.id})
        )
        self.assertEqual(customer_info.status_code, 200)
        self.assertContains(customer_info, expected)

        part_info = self.client.get(
            reverse("bom:part-info", kwargs={"part_id": self.part.id}) + "#customers"
        )
        self.assertEqual(part_info.status_code, 200)
        self.assertContains(part_info, expected)

        preview_url = (
            reverse(
                "bom:part-customer-price-create-for-customer",
                kwargs={
                    "part_id": self.part.id,
                    "customer_id": self.customer.id,
                },
            )
            + "?from=part"
        )
        peer_response = self.client.get(preview_url)
        self.assertEqual(peer_response.status_code, 200)
        html = peer_response.content.decode()
        peer_table = html[
            html.find('id="customer-price-peer-table"') : html.find(
                "</table>", html.find('id="customer-price-peer-table"')
            )
        ]
        self.assertIn(expected, peer_table)

    def test_saved_price_surfaces_show_dash_when_revision_null(self):
        """Null part_revision renders '-' under the identifying cell on all three surfaces."""
        row = create_a_fake_customer_price(self.customer, self.part)
        row.part_revision = None
        row.save(update_fields=["part_revision"])

        customer_info = self.client.get(
            reverse("bom:customer-info", kwargs={"customer_id": self.customer.id})
        )
        self.assertEqual(customer_info.status_code, 200)
        latest = list(customer_info.context["latest_prices"])
        self.assertEqual(len(latest), 1)
        self.assertIsNone(latest[0].part_revision)
        # Identifying cell secondary line is the bare dash from the null branch.
        self.assertRegex(
            customer_info.content.decode(),
            r'opacity-70">\s*-\s*<',
        )

        part_info = self.client.get(
            reverse("bom:part-info", kwargs={"part_id": self.part.id}) + "#customers"
        )
        self.assertEqual(part_info.status_code, 200)
        customers = list(part_info.context["customer_prices"])
        self.assertEqual(len(customers), 1)
        self.assertIsNone(customers[0].part_revision)
        self.assertRegex(
            part_info.content.decode(),
            r'opacity-70">\s*-\s*<',
        )

        preview_url = (
            reverse(
                "bom:part-customer-price-create-for-customer",
                kwargs={
                    "part_id": self.part.id,
                    "customer_id": self.customer.id,
                },
            )
            + "?from=part"
        )
        peer_response = self.client.get(preview_url)
        self.assertEqual(peer_response.status_code, 200)
        peer_prices = list(peer_response.context["preview"]["peer_prices"])
        self.assertTrue(peer_prices)
        self.assertIsNone(peer_prices[0].part_revision)
        html = peer_response.content.decode()
        peer_table = html[
            html.find('id="customer-price-peer-table"') : html.find(
                "</table>", html.find('id="customer-price-peer-table"')
            )
        ]
        self.assertRegex(peer_table, r'opacity-70">\s*-\s*<')
