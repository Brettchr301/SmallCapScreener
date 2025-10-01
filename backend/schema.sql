CREATE TABLE IF NOT EXISTS screener_settings (
    setting_key TEXT UNIQUE,
    setting_value TEXT,
    updated_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS screener_companies (
    symbol TEXT UNIQUE,
    company_name TEXT,
    exchange TEXT,
    sector TEXT,
    industry TEXT,
    market_cap REAL,
    cap_category TEXT,
    last_price REAL,
    beta REAL,
    volume_avg REAL,
    description TEXT,
    ceo TEXT,
    full_time_employees INTEGER,
    website TEXT,
    ipo_date TEXT,
    cik TEXT,
    last_div REAL,
    div_yield REAL,
    pe_ratio REAL,
    fetched_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS screener_financials (
    symbol TEXT,
    fiscal_year INTEGER,
    revenue REAL,
    cost_of_revenue REAL,
    gross_profit REAL,
    operating_income REAL,
    net_income REAL,
    interest_expense REAL,
    income_tax_expense REAL,
    ebitda REAL,
    operating_expenses REAL,
    total_assets REAL,
    total_current_assets REAL,
    cash_and_equivalents REAL,
    total_debt REAL,
    total_current_liabilities REAL,
    total_liabilities REAL,
    total_equity REAL,
    goodwill REAL,
    intangible_assets REAL,
    operating_cash_flow REAL,
    capital_expenditure REAL,
    free_cash_flow REAL,
    dividends_paid REAL,
    share_repurchase REAL,
    shares_outstanding REAL,
    institutional_ownership_pct REAL,
    insider_ownership_pct REAL,
    raw_income_json TEXT,
    raw_balance_json TEXT,
    raw_cashflow_json TEXT,
    fetched_at TIMESTAMP,
    UNIQUE(symbol, fiscal_year)
);

CREATE TABLE IF NOT EXISTS screener_mckinsey_metrics (
    symbol TEXT UNIQUE,
    roic_current REAL,
    roic_5yr_avg REAL,
    roic_5yr_stdev REAL,
    roic_stability_score INTEGER,
    roic_vs_industry TEXT,
    revenue_cagr_5yr REAL,
    operating_margin_current REAL,
    operating_margin_5yr_avg REAL,
    wacc_estimated REAL,
    cost_of_equity REAL,
    cost_of_debt REAL,
    debt_to_equity REAL,
    economic_profit REAL,
    ep_spread REAL,
    ev_to_invested_capital REAL,
    free_cash_flow_yield REAL,
    peg_ratio REAL,
    reinvestment_rate REAL,
    is_hidden_gem BOOLEAN,
    gem_score REAL,
    mc_to_pretax_income REAL,
    computed_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS screener_industry_benchmarks (
    industry TEXT UNIQUE,
    sector TEXT,
    avg_roic REAL,
    median_roic REAL,
    avg_operating_margin REAL,
    avg_revenue_growth REAL,
    avg_wacc REAL,
    company_count INTEGER,
    computed_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS screener_xbrl_facts (
    symbol TEXT UNIQUE,
    cik TEXT,
    entity_name TEXT,
    facts_json TEXT,
    fetched_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS screener_fetch_log (
    fetch_type TEXT,
    symbol TEXT,
    status TEXT,
    api_calls_used INTEGER DEFAULT 1,
    error_message TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
