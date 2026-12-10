from scripts.demo.seed_demo_data import demo_accounts


def test_demo_advisor_capacity():
    accounts = demo_accounts(10000, 300)
    assert len([a for a in accounts if a[1] == "advisor"]) >= 34
    assert ("covan.a@example.invalid", "advisor", "Cố vấn Demo A") in accounts
