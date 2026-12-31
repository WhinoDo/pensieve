import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import { isLocalDesktopLocation } from './base.ts';

describe('isLocalDesktopLocation', () => {
  it('recognizes macOS/Linux and Windows WebView2 local desktop origins', () => {
    assert.equal(isLocalDesktopLocation({ protocol: 'pensieve:', hostname: 'app', port: '' }), true);
    assert.equal(isLocalDesktopLocation({ protocol: 'pensieve:', hostname: 'localhost', port: '' }), true);
    assert.equal(isLocalDesktopLocation({ protocol: 'http:', hostname: 'pensieve.localhost', port: '' }), true);
    assert.equal(isLocalDesktopLocation({ protocol: 'https:', hostname: 'pensieve.localhost', port: '' }), true);
    assert.equal(isLocalDesktopLocation({ protocol: 'PENSIEVE:', hostname: 'APP' }), true);
  });

  it('rejects remote hosts, unexpected ports, and untrusted schemes', () => {
    assert.equal(isLocalDesktopLocation({ protocol: 'https:', hostname: 'pensieve.example.com', port: '' }), false);
    assert.equal(isLocalDesktopLocation({ protocol: 'http:', hostname: 'pensieve.app', port: '' }), false);
    assert.equal(isLocalDesktopLocation({ protocol: 'http:', hostname: 'pensieve.localhost', port: '8080' }), false);
    assert.equal(isLocalDesktopLocation({ protocol: 'pensieve:', hostname: 'app', port: '80' }), false);
    assert.equal(isLocalDesktopLocation({ protocol: 'pensieve:', hostname: 'other', port: '' }), false);
    assert.equal(isLocalDesktopLocation({ protocol: 'http:', hostname: '127.0.0.1', port: '8095' }), false);
    assert.equal(isLocalDesktopLocation(null), false);
    assert.equal(isLocalDesktopLocation(undefined), false);
  });
});
