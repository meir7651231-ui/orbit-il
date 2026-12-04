"""Package 6: the committee dashboard, the owner's (admin) screens, the apartment-owner
view, and the monthly / half-yearly / annual reports (plan 4.7, 4.8 step 4).

Server-rendered Hebrew RTL HTML (Jinja2, a little HTMX), no build step. The screens
hold no business rules: every action calls a function of packages 2-5.

- web.py                 templates, formatting, flash messages, the HTML error pages
- auth_otp.py            /login, /logout: one-time code sent through the MessagingProvider
- routes_committee.py    /dashboard/{building_id}/...   (committee members; the admin too)
- routes_admin.py        /admin/...                      (the company owner)
- routes_owner_viewer.py /owner/...                      (an apartment owner: own statement, building reports)
- reports.py             month close, monthly report PDFs, half-year report, annual pack, full export
"""
