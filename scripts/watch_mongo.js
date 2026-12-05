// Live view of the model_versions collection (polls every 2s; works on standalone Mongo,
// which has no change streams). Prints a snapshot, then every document whose sync.synced_at changed.
//
//   docker compose exec mongo mongosh --quiet models /scripts/watch_mongo.js
//
const seen = {}; // "name:version" -> last synced_at (ms)

function show(d, label) {
  print("─".repeat(60));
  print(`${label}  ${new Date().toISOString()}`);
  print(`model:   ${d.name} v${d.version}  |  champion: ${d.champion}`);
  print(`aliases: ${JSON.stringify(d.aliases)}`);
  print(`tags:    ${JSON.stringify(d.tags)}`);
  print(`config:  ${JSON.stringify(d.config)}`);
  print(`metrics: accuracy=${d.metrics.accuracy}  f1=${d.metrics.f1_score}`);
  print(`synced:  ${d.sync.synced_at.toISOString()}  (schema v${d.sync.schema_version})`);
}

let first = true;
print("Watching models.model_versions ... (Ctrl+C to stop)");
while (true) {
  const docs = db.model_versions.find({}, { _id: 0 }).sort({ name: 1, version: 1 }).toArray();
  for (const d of docs) {
    const key = `${d.name}:${d.version}`;
    const ts = d.sync.synced_at.getTime();
    if (seen[key] === ts) continue;
    const label = first ? "EXISTING" : seen[key] === undefined ? "CREATED " : "UPDATED ";
    seen[key] = ts;
    show(d, label);
  }
  first = false;
  sleep(2000);
}
