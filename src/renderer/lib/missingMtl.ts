export interface MissingMtl {
  fileName: string;
  missingMtl: string[];
}

/** Why imported OBJ meshes came in without their colors, and what to do. */
export function missingMtlMessage(files: MissingMtl[]): string {
  const lines = files.map(({ fileName, missingMtl }) =>
    `${fileName} uses ${missingMtl.join(', ')}, which was not found.`);
  return `${lines.join('\n')}\nThe geometry was imported without its colors and textures. ` +
    'To apply them, put the .mtl file and its images in the same folder as the .obj, then import it again.';
}
