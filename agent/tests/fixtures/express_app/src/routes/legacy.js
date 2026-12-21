// Never mounted anywhere: uapi should list it as unmounted.
import { Router } from 'express';

const legacy = Router();

legacy.get('/ping', (req, res) => res.send('pong'));

export default legacy;
