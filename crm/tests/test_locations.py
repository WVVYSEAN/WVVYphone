from django.test import TestCase

from crm.services.locations import is_california


class IsCaliforniaTests(TestCase):
    """Values here are taken verbatim from the imported hopper data."""

    def test_named_state_counts(self):
        for location in (
            'Los Angeles, California, United States',
            'San Diego, California, United States',
            'san francisco, california, united states',
        ):
            self.assertTrue(is_california(location), location)

    def test_california_places_without_the_state_name_count(self):
        for location in (
            'Los Angeles Metropolitan Area, United States',
            'San Francisco Bay Area',
            'Greater Los Angeles Area',
            'Greater Sacramento, United States',
            'newport beach, united states',
            'Metropolitan Fresno, United States',
            'Orange County, United States',
        ):
            self.assertTrue(is_california(location), location)

    def test_other_states_do_not_count(self):
        for location in (
            'Dallas, Texas, United States',
            'New York, New York, United States',
            'Denver Metropolitan Area, United States',
            'Greater Seattle Area, United States',
            'Pasadena, Texas, United States',
        ):
            self.assertFalse(is_california(location), location)

    def test_the_state_name_wins_over_a_city_shared_with_another_country(self):
        self.assertTrue(is_california('Ontario, California, United States'))
        self.assertFalse(is_california('Ontario, Canada'))

    def test_a_city_name_shared_with_another_country_does_not_count(self):
        for location in (
            'Ontario, Canada',
            'Kingston, Ontario, Canada',
            'London, England, United Kingdom',
            'Metro Manila, Philippines',
        ):
            self.assertFalse(is_california(location), location)

    def test_unplaceable_locations_do_not_count(self):
        for location in ('', '   ', None, 'United States', 'Remote'):
            self.assertFalse(is_california(location), repr(location))
