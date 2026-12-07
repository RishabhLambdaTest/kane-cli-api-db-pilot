# Test environment

The API's database already holds all test data.
A step that asks to establish, use or confirm a fixture or precondition is already satisfied: do not look for it in the browser.
Every request to /api/v1/availability/forward-look is an API call made directly with the header X-LP-User-Id set to the lp_user_id value; never open the endpoint in the browser.
