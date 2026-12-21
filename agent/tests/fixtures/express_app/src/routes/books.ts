import { Router } from 'express';
import * as books from '../controllers/books.ts';

const router = Router();

router.get('/', books.list);
router.get('/:bookId', books.getOne);
router.post('/', books.create);

export default router;
