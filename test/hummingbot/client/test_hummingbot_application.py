import asyncio
import unittest

from hummingbot.client.hummingbot_application import HummingbotApplication


class HummingbotApplicationTest(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.app = HummingbotApplication()

    def tearDown(self) -> None:
        # The application has begun tasks in the background, for example for the exchange rates. Left alone, they would
        # run during a later test, and delete the rates that it has set.
        tasks = asyncio.all_tasks(self.app.ev_loop)
        for task in tasks:
            task.cancel()
        self.app.ev_loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
        super().tearDown()

    def test_set_strategy_file_name(self):
        strategy_name = "some-strategy"
        file_name = f"{strategy_name}.yml"
        self.app.strategy_file_name = file_name

        self.assertEqual(file_name, self.app.strategy_file_name)

    def test_set_strategy_file_name_to_none(self):
        strategy_name = "some-strategy"
        file_name = f"{strategy_name}.yml"

        self.app.strategy_file_name = None

        self.assertEqual(None, self.app.strategy_file_name)

        self.app.strategy_file_name = file_name
        self.app.strategy_file_name = None

        self.assertEqual(None, self.app.strategy_file_name)
