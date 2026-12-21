import type { Request, Response } from 'express';

export function list(req: Request, res: Response) {
  res.json([{ id: 1, title: 'Dune', price: 9.99 }]);
}

export function getOne(req: Request, res: Response) {
  res.json({ id: Number(req.params.bookId), title: 'Dune', price: 9.99 });
}

export function create(req: Request, res: Response) {
  const { title, price } = req.body;
  res.status(201).json({ id: 3, title, price });
}
