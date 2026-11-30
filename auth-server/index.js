const express = require("express");

const app = express();
const PORT = process.env.PORT || 3000;

app.get("/", (req, res) => {
  res.send("RSS League Bot authentication server is running!");
});

app.get("/status", (req, res) => {
  res.json({
    online: true,
    service: "RSS League Auth"
  });
});

app.listen(PORT, () => {
  console.log(`Auth server running on port ${PORT}`);
});
