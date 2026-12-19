import assert from 'node:assert/strict'
import { describe, it } from 'node:test'

import { isMissingLms, MISSING_LABEL, missingTitle } from './missing.ts'

describe('missing-in-LMS flag', () => {
  it('is true only when the sync stamped missing_since', () => {
    assert.equal(isMissingLms({ missing_since: '2026-12-19T00:00:00' }), true)
    assert.equal(isMissingLms({ missing_since: null }), false)
    assert.equal(isMissingLms({}), false)
    assert.equal(isMissingLms(null), false)
  })

  it('labels the badge and explains the file is still local', () => {
    assert.equal(MISSING_LABEL, 'removed in Brightspace')
    assert.match(missingTitle('slides.html'), /slides\.html/)
    assert.match(missingTitle('slides.html'), /still here|kept/i)
  })
})
