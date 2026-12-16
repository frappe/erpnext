from erpnext.controllers.item_variant import generate_keyed_value_combinations
from erpnext.tests.utils import ERPNextTestSuite


class TestItemVariant(ERPNextTestSuite):
	def test_generate_keyed_value_combinations_ignores_empty_attributes(self):
		combinations = generate_keyed_value_combinations(
			{"Test Colour": ["Red", "Blue"], "Test Size": ["Small", "Large"], "Test Fit": []}
		)

		self.assertEqual(len(combinations), 4)
		self.assertNotIn("Test Fit", combinations[0])

		single_attribute_combinations = generate_keyed_value_combinations(
			{"Test Colour": ["Red", "Blue"], "Test Size": []}
		)
		self.assertEqual(single_attribute_combinations, [{"Test Colour": "Red"}, {"Test Colour": "Blue"}])
