import asyncio
import time
import uuid

from wikibaseintegrator import WikibaseIntegrator, wbi_login

from arw.db.fast_wbi import FastWbi

login_instance = wbi_login.Clientlogin(
    mediawiki_api_url="http://localhost/w/api.php",
    user="Admin",
    password="changethispassword",
)

wbi = WikibaseIntegrator(login=login_instance)

BATCH_SIZE = 1000
items_payload = []

for i in range(1, BATCH_SIZE + 1):
    # UUIDv4 + index guarantees absolute collision resistance across runs and items
    unique_id = f"{i:04d}-{uuid.uuid4().hex}"
    name = f"Item {unique_id}"
    description = f"Generated batch entity {unique_id}"

    item = wbi.item.new()
    item.labels.set("en", name)
    item.descriptions.set("en", description)

    items_payload.append(item.get_json())

start = time.perf_counter()
asyncio.run(FastWbi().write(items_payload))

end = time.perf_counter()
elapsed_ms = (end - start) * 1000

print(f"Successfully staged and submitted {len(items_payload)} items.")
print(f"Elapsed time: {elapsed_ms:.2f} ms")
