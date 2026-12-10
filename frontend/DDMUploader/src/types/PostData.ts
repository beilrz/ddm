import type {ExtractionStates} from "@uploader/types/ExtractionStates";

export type BlueprintPostData = {
  consent: boolean,
  extractedData: any[],
  status: ExtractionStates
}

export type PostData = Record<number, BlueprintPostData>

// Content of the file "data_donation.json" sent to the server. The extracted
// data of each blueprint is sent in a separate file (see useDataSubmitter).
export type DonationManifest = Record<string, Omit<BlueprintPostData, 'extractedData'>>
