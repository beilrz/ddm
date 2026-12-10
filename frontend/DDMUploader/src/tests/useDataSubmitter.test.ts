import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { ref } from 'vue';
import JSZip from 'jszip';
import {
  createDonationZip,
  getBlueprintDataFilename,
  MANIFEST_FILENAME,
  useDataSubmitter
} from '@uploader/composables/useDataSubmitter';
import { PostData } from '@uploader/types/PostData';
import { UploaderOutcome } from '@uploader/types/UploaderOutcome';

async function readZip(blob: Blob): Promise<Record<string, any>> {
  const zip = await JSZip.loadAsync(blob);
  const content: Record<string, any> = {};
  for (const name of Object.keys(zip.files)) {
    content[name] = JSON.parse(await zip.file(name).async('string'));
  }
  return content;
}

describe('createDonationZip', () => {
  it('writes a manifest and one data file per blueprint', async () => {
    const postData: PostData = {
      1: { consent: true, extractedData: [{ name: 'Alice' }, { name: 'Zoë 😀' }], status: 'success' },
      2: { consent: false, extractedData: [], status: 'success' }
    };

    const content = await readZip(await createDonationZip(postData));

    expect(Object.keys(content).sort()).toEqual(['blueprint_1.json', 'blueprint_2.json', MANIFEST_FILENAME]);
    expect(content[MANIFEST_FILENAME]).toEqual({
      1: { consent: true, status: 'success' },
      2: { consent: false, status: 'success' }
    });
    expect(content[getBlueprintDataFilename(1)]).toEqual([{ name: 'Alice' }, { name: 'Zoë 😀' }]);
    expect(content[getBlueprintDataFilename(2)]).toEqual([]);
  });

  it('does not include extracted data in the manifest', async () => {
    const postData: PostData = {
      7: { consent: true, extractedData: [{ secret: 'value' }], status: 'success' }
    };

    const content = await readZip(await createDonationZip(postData));

    expect(JSON.stringify(content[MANIFEST_FILENAME])).not.toContain('secret');
    expect(content[MANIFEST_FILENAME][7]).not.toHaveProperty('extractedData');
  });
});

describe('useDataSubmitter', () => {
  let postedBlob: Blob | null = null;

  beforeEach(() => {
    postedBlob = null;
    document.body.innerHTML = '<form id="uploader-form"><input type="hidden" name="csrfmiddlewaretoken" value="token"></form>';
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init: { body: FormData }) => {
      postedBlob = init.body.get('post_data') as Blob;
      return { redirected: false };
    }));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('submits the extracted data of consented blueprints only', async () => {
    const uploaderOutcomes = ref<Record<number, UploaderOutcome>>({
      10: {
        uploaderName: 'Uploader',
        blueprintNames: { 1: 'Blueprint A', 2: 'Blueprint B' },
        consentMap: { 1: true, 2: false },
        uploaderState: 'success',
        blueprintStates: {
          1: { state: 'success', i18nState: null, errorsToDisplay: [] },
          2: { state: 'success', i18nState: null, errorsToDisplay: [] }
        },
        extractionOutcome: {
          1: { blueprintId: 1, extractedData: [{ name: 'Alice' }] },
          2: { blueprintId: 2, extractedData: [{ name: 'Bob' }] }
        }
      } as unknown as UploaderOutcome
    });

    const { submitDonation } = useDataSubmitter(uploaderOutcomes, '/submit');
    expect(await submitDonation()).toBe(true);

    expect(postedBlob).not.toBeNull();
    const content = await readZip(postedBlob);
    expect(content[MANIFEST_FILENAME]).toEqual({
      1: { consent: true, status: 'success' },
      2: { consent: false, status: 'success' }
    });
    expect(content[getBlueprintDataFilename(1)]).toEqual([{ name: 'Alice' }]);
    expect(content[getBlueprintDataFilename(2)]).toEqual([]);
  });
});
