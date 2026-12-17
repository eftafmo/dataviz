from django.urls import reverse

from dv.tests.test_search.base import SearchViewTestCase


class TestTypeahead(SearchViewTestCase):
    url = reverse("api:search_programme_typeahead")

    def test_missing_auto_name_is_bad_request(self):
        # select2 always sends auto_name; direct hits (bots, stale links) may not
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 400)

    def test_invalid_auto_name_is_bad_request(self):
        resp = self.client.get(self.url, {"auto_name": "nope", "auto_value": "ab"})
        self.assertEqual(resp.status_code, 400)

    def test_valid_auto_name_returns_matching_facets(self):
        self.search_mock.return_value = {
            "results": [],
            "hits": 0,
            "facets": {"fields": {"state_name": [("Romania", 3), ("Poland", 2)]}},
        }
        resp = self.client.get(
            self.url, {"auto_name": "state_name", "auto_value": "rom"}
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["results_for"], "state_name")
        self.assertEqual(data["results"], [{"id": "Romania", "text": "Romania (3)"}])
