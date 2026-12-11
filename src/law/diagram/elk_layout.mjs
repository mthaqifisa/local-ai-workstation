// Lay out one ELK graph (JSON on stdin) and print the laid-out graph (JSON on stdout). law.diagram builds the
// graph and draws the result; this file only runs elkjs (ADR-0038). LAW_DIAGRAM_MODULES names the folder that holds
// node_modules/elkjs (~/LAW/runtime/diagram, installed by `law install --only diagram-tools`).
import { createRequire } from 'node:module'
import { join } from 'node:path'

const base = process.env.LAW_DIAGRAM_MODULES
if (!base) {
  process.stderr.write('LAW_DIAGRAM_MODULES is not set\n')
  process.exit(2)
}
const require = createRequire(join(base, 'package.json'))
const ELK = require('elkjs/lib/elk.bundled.js')

let input = ''
process.stdin.setEncoding('utf8')
for await (const chunk of process.stdin) input += chunk
try {
  const laid = await new ELK().layout(JSON.parse(input))
  process.stdout.write(JSON.stringify(laid))
} catch (err) {
  process.stderr.write(String(err && err.message ? err.message : err) + '\n')
  process.exit(1)
}
