db = db.getSiblingDB("shop");
db.customers.insertMany([
  { name: "Ada", email: "ada@example.com", address: { city: "London" } },
  { name: "Linus", email: "linus@example.com" },
]);
const ada = db.customers.findOne({ name: "Ada" });
db.orders.insertMany([
  { customer_id: ada._id, total: 10.5, items: [{ sku: "a" }] },
  { customer_id: ada._id, total: 20 },
]);
db.createUser({ user: "reader", pwd: "reader_pw", roles: [{ role: "read", db: "shop" }] });
db.createUser({ user: "writer", pwd: "writer_pw", roles: [{ role: "readWrite", db: "shop" }] });
