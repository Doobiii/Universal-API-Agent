import { Router } from 'express';
import { requireAuth } from '../middleware/auth.js';

const router = Router();

router.get('/', (req, res) => {
  const { page, limit } = req.query;
  res.json([{ id: 1, name: 'Ada', email: 'ada@example.com' }]);
});

router.get('/:id', (req, res) => {
  res.json({ id: Number(req.params.id), name: 'Ada', email: 'ada@example.com' });
});

router.post('/', requireAuth, (req, res) => {
  const { name, email } = req.body;
  if (!name) return res.status(400).json({ error: 'name is required' });
  res.status(201).json({ id: 2, name, email });
});

router.patch('/:id', requireAuth, (req, res) => {
  const name = req.body.name;
  res.json({ id: Number(req.params.id), name });
});

router.delete('/:id', requireAuth, (req, res) => res.sendStatus(204));

export default router;
