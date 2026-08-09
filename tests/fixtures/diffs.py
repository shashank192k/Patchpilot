"""Hand-written diffs covering every shape the parser must survive.

Hunk line counts are exact — unidiff validates them and rejects the whole patch if the
`@@` header disagrees with the body, so a sloppy fixture fails loudly rather than
silently exercising a different code path.
"""

from __future__ import annotations

#: modified + lockfile + rename + delete + add, in one patch
MIXED_DIFF = """diff --git a/src/account.py b/src/account.py
index 1234567..89abcde 100644
--- a/src/account.py
+++ b/src/account.py
@@ -10,5 +10,6 @@ class Account:
     def withdraw(self, amount):
-        if amount > self.balance:
+        if amount >= self.balance:
             raise ValueError("insufficient")
         self.balance -= amount
+        self.log.info("withdrew")
         return self.balance
diff --git a/package-lock.json b/package-lock.json
index aaa1111..bbb2222 100644
--- a/package-lock.json
+++ b/package-lock.json
@@ -1,2 +1,2 @@
-  "version": "1.0.0",
+  "version": "1.0.1",
   "lockfileVersion": 3,
diff --git a/src/old.py b/src/renamed.py
similarity index 90%
rename from src/old.py
rename to src/renamed.py
index ccc3333..ddd4444 100644
--- a/src/old.py
+++ b/src/renamed.py
@@ -1,2 +1,2 @@
-x = 1
+x = 2
 y = 3
diff --git a/src/gone.py b/src/gone.py
deleted file mode 100644
index eee5555..0000000
--- a/src/gone.py
+++ /dev/null
@@ -1,2 +0,0 @@
-a = 1
-b = 2
diff --git a/web/widget.tsx b/web/widget.tsx
new file mode 100644
index 0000000..fff6666
--- /dev/null
+++ b/web/widget.tsx
@@ -0,0 +1,3 @@
+export function Widget() {
+  return <div />;
+}
"""

#: two hunks in one file — exercises per-hunk line-number tracking
TWO_HUNK_DIFF = """diff --git a/svc/handler.py b/svc/handler.py
index 1111111..2222222 100644
--- a/svc/handler.py
+++ b/svc/handler.py
@@ -5,3 +5,4 @@ import os
 import sys
+import json

 LIMIT = 10
@@ -40,4 +41,4 @@ def handle(request):
     payload = request.body
-    return process(payload)
+    return process(payload, strict=True)


"""

#: the API-contract scenario: a signature gains a required parameter
SIGNATURE_CHANGE_DIFF = """diff --git a/lib/pricing.py b/lib/pricing.py
index 3333333..4444444 100644
--- a/lib/pricing.py
+++ b/lib/pricing.py
@@ -8,2 +8,2 @@ from decimal import Decimal
-def compute_fee(amount, rate):
+def compute_fee(amount, rate, currency):
     return amount * rate
"""

#: A PURE DELETION — the whole hunk removes a guard clause and adds nothing. There is no
#: `+` line anywhere, so a reviewer restricted to added lines is structurally unable to
#: say a word about it. "Removed null check" is a real bug class and a seeded one.
PURE_DELETION_DIFF = """diff --git a/lib/basket.py b/lib/basket.py
index 5555555..6666666 100644
--- a/lib/basket.py
+++ b/lib/basket.py
@@ -13,8 +13,6 @@ def apply_discount(items, percent):

 def find_cheapest(items):
     \"\"\"Return the lowest-priced item, or None for an empty basket.\"\"\"
-    if not items:
-        return None
     best = items[0]
     for item in items[1:]:
         if item.price < best.price:
"""

#: A deletion that ends the hunk, so there is no following line to anchor to.
TRAILING_DELETION_DIFF = """diff --git a/lib/cleanup.py b/lib/cleanup.py
index 7777777..8888888 100644
--- a/lib/cleanup.py
+++ b/lib/cleanup.py
@@ -20,4 +20,2 @@ def close_all(handles):
     for handle in handles:
         handle.flush()
-    for handle in handles:
-        handle.close()
"""

MALFORMED_DIFF = """diff --git a/src/x.py b/src/x.py
--- a/src/x.py
+++ b/src/x.py
@@ -1,99 +1,99 @@
-only one line here
"""
