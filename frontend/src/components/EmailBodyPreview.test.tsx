import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { EmailBodyPreview } from './EmailBodyPreview';
import { ActionRequestPreviewFields } from './ActionRequestPreviewFields';

describe('EmailBodyPreview', () => {
  it('renders formatted markdown content safely', () => {
    const { container } = render(
      <EmailBodyPreview
        markdown={'# Weekly Update\n\n- **Done**: shipped\n- [Docs](https://example.com/docs)'}
      />,
    );

    expect(container.querySelector('h1')?.textContent).toBe('Weekly Update');
    expect(container.querySelector('strong')?.textContent).toBe('Done');
    const link = screen.getByRole('link', { name: 'Docs' });
    expect(link.getAttribute('href')).toBe('https://example.com/docs');
    expect(link.getAttribute('target')).toBe('_blank');
    expect(link.getAttribute('rel')).toBe('noopener noreferrer');
  });

  it('blocks remote images and preserves alt text without rendering <img>', () => {
    const { container } = render(
      <EmailBodyPreview
        markdown={'Hello ![secret pixel](https://attacker.test/steal?k=123) world ![](https://attacker.test/blank.gif)'}
      />,
    );

    expect(container.querySelectorAll('img')).toHaveLength(0);
    expect(container.textContent).toContain('secret pixel');
    expect(container.textContent).not.toContain('attacker.test');
  });

  it('renders cid: inline images as a badge instead of a broken <img>', () => {
    const { container } = render(
      <EmailBodyPreview markdown={'Chart:\n\n![Revenue chart](cid:chart.png)'} />,
    );

    expect(container.querySelectorAll('img')).toHaveLength(0);
    expect(container.querySelector('.email-body-cid-badge')?.textContent).toBe(
      '[Inline image: Revenue chart]',
    );
  });
});

describe('ActionRequestPreviewFields markdown field', () => {
  it('renders type="markdown" fields through EmailBodyPreview', () => {
    const { container } = render(
      <ActionRequestPreviewFields
        previewFields={[
          { key: 'To', value: 'alice@example.com' },
          { key: 'Body', value: 'Hi **Alice**', type: 'markdown' },
        ]}
        params={{}}
        conversationId="conv-1"
        classPrefix="action-request-preview"
      />,
    );

    expect(container.querySelector('.markdown-preview-field')).not.toBeNull();
    expect(container.querySelector('.email-body-preview strong')?.textContent).toBe('Alice');
  });
});
