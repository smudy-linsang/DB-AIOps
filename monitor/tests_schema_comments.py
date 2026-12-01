from unittest.mock import Mock

from django.test import SimpleTestCase, tag

from monitor.bank_simulator.dialect import get_dialect
from monitor.schema_catalog import load_catalog


@tag('unit')
class SimulatorCommentTests(SimpleTestCase):
    def test_mysql_upgrade_preserves_definition_from_dict_cursor(self):
        cursor = Mock()
        cursor.fetchall.side_effect = [
            [{'table_name': 'bsim_customer', 'table_comment': '行内表说明'}],
            [{'table_name': 'bsim_customer', 'column_name': 'customer_no', 'column_comment': 'Previous note'}],
        ]
        cursor.fetchone.return_value = {
            'Table': 'bsim_customer',
            'Create Table': (
                "CREATE TABLE `bsim_customer` (\n"
                "  `customer_no` varchar(32) NOT NULL DEFAULT 'X, Y' COMMENT 'Previous note',\n"
                "  `name` varchar(64) NOT NULL\n"
                ")"
            ),
        }
        note = load_catalog()['simulator']['bsim_customer']['columns']['customer_no']

        self.assertEqual(list(get_dialect('mysql').comment_ddl(cursor)), [
            "ALTER TABLE `bsim_customer` MODIFY COLUMN `customer_no` "
            f"varchar(32) NOT NULL DEFAULT 'X, Y' COMMENT '{note}'",
        ])
