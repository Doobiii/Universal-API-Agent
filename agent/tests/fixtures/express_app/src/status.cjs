module.exports = function registerStatus(app) {
  app.get('/status', (req, res) => res.json({ uptime: process.uptime() }));
};
