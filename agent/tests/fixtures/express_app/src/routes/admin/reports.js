import express from 'express';

const reports = express.Router();

reports.get('/daily', (req, res) => res.json({ day: 'today', total: 3 }));
reports.get('/:reportId.csv', (req, res) => res.type('text/csv').send('id\n1\n'));

export default reports;
