-- Stored trade links pointed at the trade API instead of the trade site.
UPDATE trade_price_cache
   SET trade_url = replace(trade_url, 'pathofexile.com/api/trade2/search/', 'pathofexile.com/trade2/search/')
 WHERE trade_url LIKE '%pathofexile.com/api/trade2/search/%';
UPDATE planner_steps
   SET trade_url = replace(trade_url, 'pathofexile.com/api/trade2/search/', 'pathofexile.com/trade2/search/')
 WHERE trade_url LIKE '%pathofexile.com/api/trade2/search/%';
UPDATE planner_suggestions
   SET trade_url = replace(trade_url, 'pathofexile.com/api/trade2/search/', 'pathofexile.com/trade2/search/')
 WHERE trade_url LIKE '%pathofexile.com/api/trade2/search/%';
UPDATE planner_suggestions
   SET variant_json = replace(variant_json, 'pathofexile.com/api/trade2/search/', 'pathofexile.com/trade2/search/')
 WHERE variant_json LIKE '%pathofexile.com/api/trade2/search/%';
UPDATE planner_finder_runs
   SET route_json = replace(route_json, 'pathofexile.com/api/trade2/search/', 'pathofexile.com/trade2/search/')
 WHERE route_json LIKE '%pathofexile.com/api/trade2/search/%';
