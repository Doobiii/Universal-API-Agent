import { Router } from 'express';
import reports from './reports.js';

const admin = Router();

admin.get('/stats', (req, res) => res.json({ users: 10 }));
admin.use('/reports', reports);

export default admin;
