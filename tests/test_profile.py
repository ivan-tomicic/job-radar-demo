from __future__ import annotations

from jobradar.settings import Profile, approx_gross_eur


def test_current_salary_reaches_the_rating_prompt():
    p = Profile(name="T", preferences={"current_salary_eur_net_month": 2000})
    text = p.summary_for_prompt()
    assert "Current net salary: 2000 EUR/month (about 3040 EUR gross in Zagreb)" in text
    assert "not set" in Profile(name="T").summary_for_prompt()


def test_gross_from_net_is_continuous_across_tax_brackets():
    assert approx_gross_eur(2000) == 3040
    assert approx_gross_eur(4420) == 7000  # 5,000 EUR taxable: where the 35.4% bracket starts
    assert approx_gross_eur(5000) == 8120
