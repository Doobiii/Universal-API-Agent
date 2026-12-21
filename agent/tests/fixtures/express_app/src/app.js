import express from 'express';
import { API_PREFIX, PATHS } from './config/paths.js';
import { requireAuth } from './middleware/auth.js';
import { usersRouter, booksRouter, adminRouter } from './routes/index.js';
import registerStatus from './status.cjs';

const app = express();
app.use(express.json());

app.get(PATHS.health, (req, res) => res.json({ status: 'ok' }));
registerStatus(app);

app.use(`${API_PREFIX}/users`, usersRouter);
app.use(`${API_PREFIX}/v1/books`, booksRouter);
app.use(`${API_PREFIX}/v2/books`, booksRouter);
app.use(`${API_PREFIX}/admin`, requireAuth, adminRouter);

app
  .route('/api/session')
  .post((req, res) => {
    const { email, password } = req.body;
    res.json({ token: 'abc', email });
  })
  .delete(requireAuth, (req, res) => res.sendStatus(204));

if (process.env.DEBUG) {
  app.get('/debug/routes', (req, res) => res.json([]));
}

// Everything registered below this line requires auth.
app.use(requireAuth);

app.get('/api/me', (req, res) => res.json({ id: 1, name: 'Ada' }));

app.all('/api/echo', (req, res) => res.json({ method: req.method }));

app.use((err, req, res, next) => res.status(500).json({ error: err.message }));

app.listen(process.env.PORT || 3000);

export default app;
